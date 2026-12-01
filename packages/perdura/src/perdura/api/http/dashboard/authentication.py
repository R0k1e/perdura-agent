"""Single-use CLI handoff and Funnel pairing to a persistent Dashboard cookie."""

from fastapi import APIRouter, Depends, Request, Response
from perdura.api.http.boundary import boundary_problem_response
from perdura.api.http.deps import (
    NO_CACHE,
    LocalRemoteAccessMutationContextDep,
    get_dashboard_mutation_context,
    get_server_state,
)
from perdura.api.http.response_docs import APPLICATION_PROBLEM_RESPONSES
from perdura.app.application_boundary import (
    BoundaryProblem,
    RateLimitedBoundaryError,
    UnauthenticatedBoundaryError,
)
from perdura.contracts.dashboard.authentication import (
    DashboardPairingCode,
    DashboardPairingIssued,
    DashboardPairingPending,
    DashboardSignInCode,
)
from perdura.infra.persistence.security.api_token import (
    DashboardPairingAdmission,
    InstanceApiToken,
    PairingBeginStatus,
)

DASHBOARD_COOKIE_NAME = "perdura_dashboard"
DASHBOARD_COOKIE_PATH = "/ui-api/v1"
SIGN_IN_CODES_PATH = f"{DASHBOARD_COOKIE_PATH}/auth/sign-in-codes"
SESSION_EXCHANGE_PATH = f"{DASHBOARD_COOKIE_PATH}/auth/session"
PAIRING_PATH = f"{DASHBOARD_COOKIE_PATH}/auth/pairing"
PAIRING_CODES_PATH = f"{DASHBOARD_COOKIE_PATH}/auth/pairing-codes"


def is_unauthenticated_dashboard_request(method: str, path: str) -> bool:
    if method == "POST" and path in {SESSION_EXCHANGE_PATH, PAIRING_PATH}:
        return True
    return method == "GET" and path.startswith(f"{PAIRING_PATH}/")


def dashboard_cookie_name(request: Request) -> str:
    """The session cookie of the Host this request reached.

    Browsers keep cookies per host name and ignore the port, so two Hosts on
    one computer would replace each other's session under one name.
    """
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    return f"{DASHBOARD_COOKIE_NAME}_{port}"


def _set_dashboard_cookie(response: Response, request: Request, session: str) -> None:
    response.set_cookie(
        dashboard_cookie_name(request),
        session,
        max_age=10 * 365 * 24 * 60 * 60,
        path=DASHBOARD_COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )


def _pairing_authority(request: Request) -> InstanceApiToken:
    authority = get_server_state(request).api_token
    if not isinstance(authority, InstanceApiToken):
        raise RuntimeError("The Host must own its API credential.")
    return authority


router = APIRouter(tags=["authentication"], responses=APPLICATION_PROBLEM_RESPONSES)


@router.get(
    SESSION_EXCHANGE_PATH,
    status_code=204,
    operation_id="dashboardAuthentication.session",
)
async def read_session() -> Response:
    return Response(status_code=204, headers=NO_CACHE)


@router.post(
    SIGN_IN_CODES_PATH,
    response_model=DashboardSignInCode,
    operation_id="dashboardAuthentication.issueCode",
    dependencies=[Depends(get_dashboard_mutation_context)],
    openapi_extra={"security": [{"InstanceOperatorToken": []}]},
)
async def issue_sign_in_code(
    request: Request, response: Response
) -> DashboardSignInCode:
    authority = get_server_state(request).api_token
    if authority is None:
        raise RuntimeError("The authenticated Host must own its API credential.")
    response.headers.update(NO_CACHE)
    return DashboardSignInCode(code=authority.issue_dashboard_code())


@router.post(
    SESSION_EXCHANGE_PATH,
    status_code=204,
    operation_id="dashboardAuthentication.exchangeCode",
    dependencies=[Depends(get_dashboard_mutation_context)],
    openapi_extra={"security": []},
)
async def exchange_sign_in_code(
    request: Request, body: DashboardSignInCode
) -> Response:
    authority = get_server_state(request).api_token
    if authority is None:
        raise RuntimeError("The Host must own its API credential.")
    session = authority.exchange_dashboard_code(body.code)
    if session is None:
        return boundary_problem_response(
            request,
            UnauthenticatedBoundaryError(
                problem=BoundaryProblem(
                    message="The Dashboard sign-in code is invalid or expired."
                )
            ),
        )
    response = Response(status_code=204, headers=NO_CACHE)
    _set_dashboard_cookie(response, request, session)
    return response


@router.post(
    PAIRING_CODES_PATH,
    response_model=DashboardPairingIssued,
    operation_id="dashboardAuthentication.issuePairingCode",
    openapi_extra={"security": [{"InstanceOperatorToken": []}]},
)
async def issue_pairing_code(
    request: Request,
    response: Response,
    context: LocalRemoteAccessMutationContextDep,
) -> DashboardPairingIssued:
    del context
    authority = _pairing_authority(request)
    code, display = authority.issue_pairing_code()
    remote_url = get_server_state(request).transport_authority.state().remote_url
    dashboard_url = remote_url or str(request.url_for("dashboard_root_ui"))
    response.headers.update(NO_CACHE)
    return DashboardPairingIssued(
        display_code=display,
        dashboard_url=f"{dashboard_url}#code={code}",
    )


@router.post(
    PAIRING_PATH,
    response_model=DashboardPairingPending,
    operation_id="dashboardAuthentication.beginPairing",
    dependencies=[Depends(get_dashboard_mutation_context)],
    openapi_extra={"security": []},
)
async def begin_pairing(
    request: Request, body: DashboardPairingCode, response: Response
) -> DashboardPairingPending | Response:
    authority = _pairing_authority(request)
    source = request.client.host if request.client is not None else "unknown"
    status, admission = authority.begin_pairing(
        body.code,
        user_agent=request.headers.get("user-agent", ""),
        source_address=source,
    )
    if status is PairingBeginStatus.RATE_LIMITED:
        return boundary_problem_response(
            request,
            RateLimitedBoundaryError(
                problem=BoundaryProblem(
                    message="Too many pairing attempts from this address."
                )
            ),
        )
    if status is PairingBeginStatus.INVALID or admission is None:
        return boundary_problem_response(
            request,
            UnauthenticatedBoundaryError(
                problem=BoundaryProblem(
                    message="The pairing code is invalid or expired."
                )
            ),
        )
    response.headers.update(NO_CACHE)
    get_server_state(request).services.channels.invalidate_backend()
    return DashboardPairingPending(
        pairing_id=admission.pairing_id,
        display_code=admission.display_code,
        expires_in_seconds=admission.expires_in_seconds,
    )


@router.get(
    f"{PAIRING_PATH}/{{pairing_id}}",
    response_model=DashboardPairingPending,
    operation_id="dashboardAuthentication.pollPairing",
    openapi_extra={"security": []},
)
async def poll_pairing(
    request: Request, pairing_id: str, response: Response
) -> DashboardPairingPending | Response:
    authority = _pairing_authority(request)
    result = authority.poll_pairing(pairing_id)
    if isinstance(result, DashboardPairingAdmission):
        response.headers.update(NO_CACHE)
        return DashboardPairingPending(
            pairing_id=result.pairing_id,
            display_code=result.display_code,
            expires_in_seconds=result.expires_in_seconds,
        )
    if result is None:
        return boundary_problem_response(
            request,
            UnauthenticatedBoundaryError(
                problem=BoundaryProblem(
                    message="The pairing request was refused or expired."
                )
            ),
        )
    response = Response(status_code=204, headers=NO_CACHE)
    _set_dashboard_cookie(response, request, result)
    return response
