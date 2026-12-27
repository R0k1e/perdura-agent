"""Gateway-level webhook ingress composition."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from typing import Protocol

from loguru import logger
from perdura.abi.json import JsonValue
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IMAccountPermissionIdentity,
    gateway_profile_id,
)
from perdura.abi.plugin.im_presence import IMConnectionPresence
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    WebhookEndpointPermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import CREDENTIAL_MASK, redact_exact_json
from perdura.abi.plugin.webhook import WebhookIMSource
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
    RateLimitedBoundaryError,
    UnauthenticatedBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.config.service import ConfigService
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.secret_materialization import select_secret_materialization
from perdura.app.secret_operations import (
    SecretOperationPort,
)
from perdura.app.secret_reads import with_secrets
from perdura.app.webhook_use_cases import (
    AuthorizedWebhookIngress,
    WebhookRuntime,
)
from perdura.contracts.webhooks import ValidatedWebhookIngress, WebhookIngressRequest
from perdura.infra.transport.gateway.webhook.constants import _DEFAULT_MAX_BODY_BYTES
from perdura.infra.transport.gateway.webhook.models import (
    WebhookIngressError,
    WebhookIngressGuard,
)
from perdura.infra.transport.gateway.webhook.normalization import (
    normalize_runtime_headers,
)
from perdura.infra.transport.gateway.webhook.validation import (
    _validate_webhook_auth_config,
    credentials_match,
    normalize_auth,
    validate_auth,
)
from perdura.kernel.context.authorization import require_not_forbidden
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.webhooks import (
    WebhookAuthKind,
    WebhookEndpointConfig,
    WebhookEndpointId,
)
from perdura.primitive.identities import CapabilityToken, PrincipalId
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success

_JSON_VALUE = TypeAdapter(JsonValue)


def _entry_int(
    entry: dict[str, object],
    key: str,
    *,
    default_value: int,
) -> int:
    raw = entry.get(key)
    if raw is None:
        return default_value
    if isinstance(raw, bool):
        raise WebhookIngressError(
            500,
            f"Invalid webhook endpoint config: {key} must be an integer",
        )
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw)
    raise WebhookIngressError(
        500,
        f"Invalid webhook endpoint config: {key} must be an integer",
    )


def _produce_payload(
    *,
    auth: dict[str, object],
    payload: dict[str, object],
) -> dict[str, object]:
    if str(auth.get("type") or "none") != "msgraph_client_state":
        return payload
    raw_items = payload.get("value")
    if not isinstance(raw_items, list):
        return payload
    accepted_items: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            raise WebhookIngressError(403, "Invalid Microsoft Graph notification item")
        item_payload = {str(key): value for key, value in item.items()}
        item_id = str(item_payload.get("id") or "")
        if item_id:
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
        accepted_items.append(item_payload)
    normalized = dict(payload)
    normalized["value"] = accepted_items
    return normalized


def _validate_payload_auth(
    *,
    auth: dict[str, object],
    payload: dict[str, object],
) -> None:
    auth_type = str(auth.get("type") or "none")
    if auth_type != "msgraph_client_state":
        return
    expected = str(auth.get("client_state") or auth.get("secret") or "")
    raw_items = payload.get("value")
    items = raw_items if isinstance(raw_items, list) else []
    if not items:
        raise WebhookIngressError(403, "Invalid Microsoft Graph client state")
    for item in items:
        if not isinstance(item, dict):
            raise WebhookIngressError(403, "Invalid Microsoft Graph notification item")
        item_payload = {str(key): value for key, value in item.items()}
        provided = str(item_payload.get("clientState") or "")
        if not credentials_match(provided, expected):
            raise WebhookIngressError(403, "Invalid Microsoft Graph client state")


def validate_webhook_ingress(
    *,
    endpoint_id: str,
    body: bytes,
    headers: dict[str, str],
    entry: dict[str, object],
    guard: WebhookIngressGuard,
) -> ValidatedWebhookIngress:
    max_body_bytes = _entry_int(
        entry,
        "max_body_bytes",
        default_value=_DEFAULT_MAX_BODY_BYTES,
    )
    if len(body) > max_body_bytes:
        raise WebhookIngressError(
            413,
            (
                "Webhook body too large: "
                f"endpoint_id={endpoint_id!r}, body_bytes={len(body)}, "
                f"max_body_bytes={max_body_bytes}"
            ),
        )

    normalized_headers = {key.lower(): value for key, value in headers.items()}
    auth = normalize_auth(entry)
    _validate_webhook_auth_config(auth)
    validate_auth(
        auth=auth,
        headers=normalized_headers,
        body=body,
    )

    content_type = normalized_headers.get("content-type", "")
    if "application/json" not in content_type:
        raise WebhookIngressError(
            415,
            f"Expected application/json, got {content_type!r}",
        )
    try:
        raw_payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WebhookIngressError(400, f"Invalid JSON: {exc}") from exc
    if not isinstance(raw_payload, dict):
        raise WebhookIngressError(
            422,
            f"Expected JSON object, got {type(raw_payload).__name__}",
        )
    payload = {str(key): value for key, value in raw_payload.items()}
    _validate_payload_auth(auth=auth, payload=payload)
    payload = _produce_payload(auth=auth, payload=payload)

    rate_limit = _entry_int(entry, "rate_limit", default_value=0)
    guard.check_rate_limit(endpoint_id, limit=rate_limit)

    runtime_headers = normalize_runtime_headers(normalized_headers, content_type)
    return ValidatedWebhookIngress(
        payload=payload,
        headers=runtime_headers,
    )


def _mask_payload(payload: dict[str, object], *, secret: object) -> dict[str, object]:
    """Replace the exact credential value in the committed JSON body."""

    if not isinstance(secret, str) or secret == "":
        return payload
    masked = redact_exact_json(
        _JSON_VALUE.validate_python(payload),
        ((secret, CREDENTIAL_MASK),),
    )
    if not isinstance(masked, dict):
        return payload
    return {str(key): value for key, value in masked.items()}


class WebhookIMAccountPort(Protocol):
    def presence(self) -> tuple[IMConnectionPresence, ...]: ...

    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity: ...


@dataclass(frozen=True)
class ConfiguredWebhookIngressAuthenticator:
    """Resolve committed endpoint credentials before transport validation."""

    config: ConfigService
    guard: WebhookIngressGuard
    runtime: WebhookRuntime
    secret_backend: SecretOperationPort
    context_configurations: ContextRuntimeQueries
    im_accounts: WebhookIMAccountPort | None = None

    def snapshot_im_source(
        self, endpoint: WebhookEndpointConfig
    ) -> Result[WebhookIMSource | None, BoundaryError]:
        """Freeze only an endpoint-bound, currently authenticated IM account."""
        if endpoint.profile_id is None:
            return Success(None)
        account = endpoint.im_account
        if (
            account is None
            or endpoint.credential_binding is None
            or self.im_accounts is None
        ):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="IM webhook endpoint has no verified account binding."
                    )
                )
            )
        matches = tuple(
            item
            for item in self.im_accounts.presence()
            if gateway_profile_id(item.owner, item.platform, item.name)
            == endpoint.profile_id
            and item.owner == account.owner
            and item.platform == account.platform
            and item.name == account.profile_name
        )
        if len(matches) != 1:
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="IM webhook account is not bound to one live transport."
                    )
                )
            )
        try:
            identity = self.im_accounts.bound_account_permission_identity(
                profile_id=endpoint.profile_id, owner=account.owner
            )
        except (PermissionError, LookupError, ValueError):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="IM webhook authenticated transport identity is unavailable."
                    )
                )
            )
        if (
            identity.principal != account.account_identity
            or identity.service != account.service_identity
        ):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="IM webhook account binding differs from its authenticated transport."
                    )
                )
            )
        profile = self.runtime.state.gateways.profile(endpoint.profile_id)
        if profile is None:
            profile = GatewayProfile(
                profile_id=endpoint.profile_id,
                owner=account.owner,
                platform=account.platform,
                connection_name=account.profile_name,
            )
        return Success(
            WebhookIMSource(
                profile=profile,
                account=account,
                credential_binding=endpoint.credential_binding,
            )
        )

    async def authenticate_delivery(
        self,
        endpoint_id: str,
        request: WebhookIngressRequest,
    ) -> Result[AuthorizedWebhookIngress, BoundaryError]:
        try:
            self.guard.check_failed_auth(endpoint_id, request.peer)
        except WebhookIngressError as error:
            return Failure(_boundary_error(error))
        endpoint_result = _resolve_endpoint(self.runtime, endpoint_id)
        if isinstance(endpoint_result, Failure):
            return Failure(endpoint_result.failure())
        endpoint = endpoint_result.unwrap()
        source_result = self.snapshot_im_source(endpoint)
        if isinstance(source_result, Failure):
            return Failure(source_result.failure())
        source = source_result.unwrap()
        auth_result = await self._resolved_auth(endpoint)
        if isinstance(auth_result, Failure):
            self.guard.record_failed_auth(endpoint_id, request.peer)
            return Failure(auth_result.failure())
        auth = auth_result.unwrap()
        try:
            ingress = validate_webhook_ingress(
                endpoint_id=str(endpoint.endpoint_id),
                body=request.body,
                headers=request.headers,
                entry={
                    "auth": auth,
                    "max_body_bytes": endpoint.max_body_bytes,
                    "rate_limit": endpoint.rate_limit,
                },
                guard=self.guard,
            )
        except WebhookIngressError as error:
            if error.status_code in {401, 403}:
                self.guard.record_failed_auth(endpoint_id, request.peer)
            return Failure(_boundary_error(error))
        current_source = self.snapshot_im_source(endpoint)
        if isinstance(current_source, Failure):
            return Failure(current_source.failure())
        if current_source.unwrap() != source:
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="IM webhook account changed during credential verification."
                    )
                )
            )
        return Success(
            AuthorizedWebhookIngress(
                authorization=_authorization(endpoint),
                request=request,
                ingress=ValidatedWebhookIngress(
                    payload=_mask_payload(ingress.payload, secret=auth.get("secret")),
                    headers=ingress.headers,
                    im_source=source,
                ),
            )
        )

    async def authenticate_challenge(
        self,
        endpoint_id: str,
        challenge: str,
        headers: dict[str, str],
        *,
        peer: str = "",
    ) -> Result[BoundaryAuthorization, BoundaryError]:
        try:
            self.guard.check_failed_auth(endpoint_id, peer)
        except WebhookIngressError as error:
            return Failure(_boundary_error(error))
        if not challenge:
            return Failure(
                ValidationBoundaryError(
                    problem=BoundaryProblem(
                        message="Webhook validation token is required."
                    )
                )
            )
        endpoint_result = _resolve_endpoint(self.runtime, endpoint_id)
        if isinstance(endpoint_result, Failure):
            return Failure(endpoint_result.failure())
        endpoint = endpoint_result.unwrap()
        auth_result = await self._resolved_auth(endpoint)
        if isinstance(auth_result, Failure):
            self.guard.record_failed_auth(endpoint_id, peer)
            return Failure(auth_result.failure())
        auth = auth_result.unwrap()
        if endpoint.auth_kind is WebhookAuthKind.NONE:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(
                        message="Webhook challenge endpoint has no authentication policy."
                    )
                )
            )
        try:
            if endpoint.auth_kind is WebhookAuthKind.MSGRAPH_CLIENT_STATE:
                expected = str(auth.get("client_state") or "")
                if not credentials_match(challenge, expected):
                    raise WebhookIngressError(
                        403, "Invalid Microsoft Graph validation credential"
                    )
            else:
                validate_auth(
                    auth=auth,
                    headers={key.lower(): value for key, value in headers.items()},
                    body=challenge.encode("utf-8"),
                )
        except WebhookIngressError as error:
            if error.status_code in {401, 403}:
                self.guard.record_failed_auth(endpoint_id, peer)
            return Failure(_boundary_error(error))
        return Success(_authorization(endpoint))

    async def _resolved_auth(
        self,
        endpoint: WebhookEndpointConfig,
    ) -> Result[dict[str, object], BoundaryError]:
        try:
            self._require_allowed(endpoint)
        except PermissionDeniedError as error:
            # The person's rule is stated to the Host's log, not to the sender.
            logger.warning(
                "[webhook] delivery refused endpoint_id={!r} reason={!r}",
                endpoint.endpoint_id,
                error.refusal,
            )
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="This webhook endpoint accepts no deliveries."
                    )
                )
            )
        auth: dict[str, object] = {"type": endpoint.auth_kind.value}
        if endpoint.auth_kind is not WebhookAuthKind.NONE:
            credential_ref = endpoint.credential_ref
            if credential_ref is None:
                return Failure(
                    ForbiddenBoundaryError(
                        problem=BoundaryProblem(
                            message="Authenticated webhook endpoint has no credential ref."
                        )
                    )
                )
            secret = await self._resolve_credential(endpoint, str(credential_ref))
            if secret is None:
                return Failure(
                    ForbiddenBoundaryError(
                        problem=BoundaryProblem(
                            message="Webhook credential is not configured."
                        )
                    )
                )
            auth["secret"] = secret
            auth["token"] = secret
            auth["client_state"] = secret
        return Success(auth)

    def _require_allowed(self, endpoint: WebhookEndpointConfig) -> None:
        """Refuse a delivery that a rule of the owning Context forbids."""

        if endpoint.owner_context_id is None:
            return
        binding = endpoint.credential_binding
        require_not_forbidden(
            self.context_configurations.resident_lineage(endpoint.owner_context_id),
            WebhookEndpointPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                owner=IMProfileOwner.context(endpoint.owner_context_id),
                endpoint_identity=str(endpoint.endpoint_id),
            ),
            *(
                ()
                if binding is None
                else (secret_binding_object(LOCAL_INSTANCE_ID, binding),)
            ),
        )

    async def _resolve_credential(
        self, endpoint: WebhookEndpointConfig, name: str
    ) -> str | None:
        binding = endpoint.credential_binding
        if binding is None or binding.name != name:
            return None
        configuration = None
        if binding.owner.scope is OwnerScopeKind.CONTEXT:
            owner_context_id = endpoint.owner_context_id
            if owner_context_id is None:
                return None
            configuration = await self.context_configurations.plugin_configuration(
                owner_context_id, None
            )
        try:
            selected = select_secret_materialization(
                binding, configuration=configuration, instance=self.runtime.state
            )
        except PermissionError:
            return None
        return await with_secrets(
            partial(self.secret_backend.resolve, selected.address, selected.revision)
        )


def _boundary_error(error: WebhookIngressError) -> BoundaryError:
    problem = BoundaryProblem(message=error.detail)
    if error.status_code == 401:
        return UnauthenticatedBoundaryError(problem=problem)
    if error.status_code == 403:
        return ForbiddenBoundaryError(problem=problem)
    if error.status_code == 429:
        return RateLimitedBoundaryError(problem=problem)
    return ValidationBoundaryError(problem=problem)


def _resolve_endpoint(
    runtime: WebhookRuntime,
    endpoint_id: str,
) -> Result[WebhookEndpointConfig, BoundaryError]:
    endpoint = runtime.state.webhooks.endpoint(WebhookEndpointId(endpoint_id))
    if endpoint is not None:
        return Success(endpoint.config)
    return Failure(
        NotFoundBoundaryError(
            problem=BoundaryProblem(
                message=f"Webhook endpoint not found: endpoint_id={endpoint_id!r}"
            )
        )
    )


def _authorization(endpoint: WebhookEndpointConfig) -> BoundaryAuthorization:
    capability = CapabilityToken(f"webhook-ingress:{endpoint.endpoint_id}")
    return BoundaryAuthorization(
        principal_id=PrincipalId(f"webhook:{endpoint.endpoint_id}"),
        capabilities=frozenset({capability}),
    )


__all__ = [
    "ConfiguredWebhookIngressAuthenticator",
    "validate_webhook_ingress",
]
