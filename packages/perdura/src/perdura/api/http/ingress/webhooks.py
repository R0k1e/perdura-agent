"""Ingress webhook transport."""

from fastapi import APIRouter, Request, Response
from perdura.abi.plugin.webhook import WEBHOOK_INGRESS_PATH
from perdura.api.http.boundary import invoke_application, request_call_context
from perdura.api.http.deps import (
    ApplicationServicesDep,
    WebhookIngressAuthenticatorDep,
)
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    TEXT_RESPONSE_DOCUMENTATION,
)
from perdura.app.application_boundary import BoundarySourcePlane
from perdura.contracts.webhooks import WebhookIngressRequest

# No router prefix: the full path is the one template every published webhook
# URL is built from, so the route and the URL cannot drift apart.
router = APIRouter(responses=APPLICATION_PROBLEM_RESPONSES)


def _query_token(request: Request) -> str:
    validation_token = request.query_params.get("validationToken", "")
    if validation_token:
        return validation_token
    return request.query_params.get("challenge", "")


@router.get(
    WEBHOOK_INGRESS_PATH,
    status_code=200,
    response_class=Response,
    responses=TEXT_RESPONSE_DOCUMENTATION,
)
async def validate_webhook(
    endpoint_id: str,
    request: Request,
    authenticator: WebhookIngressAuthenticatorDep,
) -> Response:
    token = _query_token(request)
    authorization = await invoke_application(
        request,
        authenticator.authenticate_challenge(
            endpoint_id,
            token,
            {str(key): value for key, value in request.headers.items()},
            peer=request.client.host if request.client else "",
        ),
    )
    request.state.principal_id = authorization.principal_id
    request.state.capabilities = authorization.capabilities
    request_call_context(request, source_plane=BoundarySourcePlane.INGRESS)
    return Response(content=token, media_type="text/plain", status_code=200)


@router.post(
    WEBHOOK_INGRESS_PATH,
    status_code=200,
    response_class=Response,
    responses=TEXT_RESPONSE_DOCUMENTATION,
)
async def ingest_webhook(
    endpoint_id: str,
    request: Request,
    services: ApplicationServicesDep,
    authenticator: WebhookIngressAuthenticatorDep,
) -> Response:
    token = _query_token(request)
    if token:
        authorization = await invoke_application(
            request,
            authenticator.authenticate_challenge(
                endpoint_id,
                token,
                {str(key): value for key, value in request.headers.items()},
                peer=request.client.host if request.client else "",
            ),
        )
        request.state.principal_id = authorization.principal_id
        request.state.capabilities = authorization.capabilities
        request_call_context(request, source_plane=BoundarySourcePlane.INGRESS)
        return Response(content=token, media_type="text/plain", status_code=200)
    payload = WebhookIngressRequest(
        body=await request.body(),
        headers={str(key): value for key, value in request.headers.items()},
        peer=request.client.host if request.client else "",
    )
    authorization = await invoke_application(
        request,
        authenticator.authenticate_delivery(
            endpoint_id,
            payload,
        ),
    )
    request.state.principal_id = authorization.authorization.principal_id
    request.state.capabilities = authorization.authorization.capabilities
    context = request_call_context(request, source_plane=BoundarySourcePlane.INGRESS)
    await invoke_application(
        request,
        services.webhooks.ingest_authorized(
            context,
            services.runtime,
            endpoint_id,
            authorization.request,
            authorization.ingress,
        ),
    )
    return Response(content="ok", media_type="text/plain", status_code=200)


__all__ = ["router"]
