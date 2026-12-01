"""Dashboard transport uses the real activity use case and canonical problems."""

from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.availability import AgentRole
from perdura.api.http.boundary import request_validation_problem_response
from perdura.api.http.deps import get_application_services
from perdura.api.http.router_catalog import DASHBOARD_ROUTERS
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_activity_queries import (
    ContextActivityQueries,
    ContextActivityReadPort,
)
from perdura.app.context_activity_use_cases import ContextActivityUseCases
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_activity_reads import LocalContextActivityReads
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.message_log import (
    MessageLogCapabilityUnavailable,
    MessageLogDecodeFailed,
    PositionedMessage,
)
from perdura.primitive.identities import ContextId, LogPosition, MessageId, OccurredAt


@dataclass
class Reads:
    failure: Exception | None = None

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        LocalOperatorContextReads.authorize_operator_call(call)
        return ContextDirectory()

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        LocalOperatorContextReads.authorize_operator_call(call)
        if self.failure is not None:
            raise self.failure
        return ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Work",
                goal="Goal",
            ),
            log_position=LogPosition(0),
        )

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        await self.snapshot(call, context_id)
        return None

    async def named_time_page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        name: MessageName,
        high_water: LogPosition,
        before: tuple[OccurredAt, LogPosition] | None,
        not_before: OccurredAt | None,
        limit: int,
        only_admission_wait_anchors: bool = False,
    ) -> tuple[PositionedMessage, ...]:
        await self.snapshot(call, context_id)
        return ()


def client(reads: ContextActivityReadPort, *, authenticated: bool = True) -> TestClient:
    class Services:
        activity = ContextActivityUseCases(ContextActivityQueries(reads))

    app = FastAPI()
    for router in DASHBOARD_ROUTERS:
        app.include_router(router)
    app.add_exception_handler(
        RequestValidationError, request_validation_problem_response
    )
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator" if authenticated else None
        request.state.capabilities = frozenset()
        return await call_next(request)

    return TestClient(app, headers={"X-Request-ID": "activity-transport"})


def test_catalog_activity_route_returns_an_honest_empty_projection() -> None:
    with client(Reads()) as http:
        response = http.get("/ui-api/v1/contexts/work/activity")
    assert response.status_code == 200, response.text
    assert response.json()["context_id"] == "work"
    assert response.json()["creation_evidence"] == "unavailable"
    assert response.json()["items"] == []
    assert response.json()["next_cursor"] is None


@pytest.mark.parametrize(
    "query",
    ({"cursor": "invalid"}, {"filter": "other"}, {"limit": 0}, {"limit": 1001}),
)
def test_activity_query_errors_are_canonical_client_problems(query) -> None:
    with client(Reads()) as http:
        response = http.get("/ui-api/v1/contexts/work/activity", params=query)
    assert response.status_code == 400, response.text
    assert response.json()["detail"]["code"] == "validation"


@pytest.mark.parametrize(
    "failure,status,code",
    (
        (ContextAccessDenied("Denied"), 403, "forbidden"),
        (ContextRuntimeUnavailableError(ContextId("work")), 503, "unavailable"),
        (RuntimeError("Corrupt stored fact"), 500, "internal"),
    ),
)
def test_activity_refusals_preserve_the_existing_boundary(
    failure, status, code
) -> None:
    with client(Reads(failure)) as http:
        response = http.get("/ui-api/v1/contexts/work/activity")
    assert response.status_code == status, response.text
    assert response.json()["detail"]["code"] == code


def test_activity_requires_an_authenticated_operator() -> None:
    with client(Reads(), authenticated=False) as http:
        response = http.get("/ui-api/v1/contexts/work/activity")
    assert response.status_code == 401, response.text
    assert response.json()["detail"]["code"] == "unauthenticated"


def test_read_only_global_post_uses_the_same_operator_read_boundary() -> None:
    with client(Reads()) as http:
        response = http.post("/ui-api/v1/activity/query", json={})
        malformed = http.post("/ui-api/v1/activity/query", json={"filter": "unknown"})
    assert response.status_code == 200, response.text
    assert response.json()["sources"] == []
    assert response.json()["items"] == []
    assert malformed.status_code == 400, malformed.text
    with client(Reads(), authenticated=False) as http:
        denied = http.post("/ui-api/v1/activity/query", json={})
    assert denied.status_code == 401, denied.text
    assert denied.json()["detail"]["code"] == "unauthenticated"


def test_actual_adapter_reports_missing_index_capability_as_unavailable(
    tmp_path,
) -> None:
    contexts = MagicMock(spec=ContextSupervisor)
    contexts.snapshot = AsyncMock(
        return_value=ContextState(
            record=ContextRecord(
                context_id=ContextId("work"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Work",
                goal="Goal",
            ),
            log_position=LogPosition(0),
        )
    )
    contexts.read_named_before_time = AsyncMock(
        side_effect=MessageLogCapabilityUnavailable(
            location="SQLiteMessageLog.read_named_before_time",
            path=tmp_path / "domain.db",
            capability="named_time_read",
        )
    )
    reads = LocalContextActivityReads(
        contexts=contexts,
        coordinator=ContextAdmissionCoordinator(),
        reads=MagicMock(spec=LocalOperatorContextReads),
    )
    with client(reads) as http:
        response = http.get("/ui-api/v1/contexts/work/activity")
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "unavailable"


@pytest.mark.parametrize("opening_known", (False, True))
def test_actual_adapter_never_labels_a_damaged_stored_message_as_client_input(
    opening_known, tmp_path
) -> None:
    contexts = MagicMock(spec=ContextSupervisor)
    contexts.snapshot = AsyncMock(
        return_value=ContextState(
            record=ContextRecord(
                context_id=ContextId("work"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Work",
                goal="Goal",
                opened_message_id=MessageId("opening") if opening_known else None,
            ),
            log_position=LogPosition(1),
        )
    )
    failure = MessageLogDecodeFailed(
        path=tmp_path / "domain.db",
        scope=MessageScope.CONTEXT,
        position=LogPosition(1),
        message_id="damaged",
        name="context.opened",
        actual_version=1,
        supported_versions=(1,),
        actual_generation=1,
        expected_generation=1,
        reason="Stored payload is damaged",
    )
    contexts.get_message = AsyncMock(side_effect=failure)
    contexts.read_named_before_time = AsyncMock(side_effect=failure)
    reads = LocalContextActivityReads(
        contexts=contexts,
        coordinator=ContextAdmissionCoordinator(),
        reads=MagicMock(spec=LocalOperatorContextReads),
    )
    with client(reads) as http:
        response = http.get("/ui-api/v1/contexts/work/activity")
    assert response.status_code == 500, response.text
    assert response.json()["detail"]["code"] == "internal"
