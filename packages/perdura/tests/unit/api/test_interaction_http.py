from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.api.http.deps import get_application_services
from perdura.api.http.public.interactions import router
from perdura.contracts.messaging.interactions import InteractionResponseReceipt
from returns.result import Success


class _Interactions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def respond(self, context_id, reply, *, call_context):
        del call_context
        self.calls.append((context_id, reply))
        return Success(
            InteractionResponseReceipt(
                status="ok",
                context_id="context-1",
                run_id="run-1",
                message_id="response-message-1",
            )
        )


class _Services:
    def __init__(self) -> None:
        self.runtime = object()
        self.interactions = _Interactions()


def test_interaction_route_calls_only_injected_application_service() -> None:
    services = _Services()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = lambda: services
    response = TestClient(app).post(
        "/api/v1/contexts/context-1/channels/messages/respond",
        headers={
            "X-Request-ID": "interaction-request",
            "Idempotency-Key": "interaction-command",
        },
        json={
            "channel_id": "channel-1",
            "reply_to_message_id": "message-1",
            "response": {
                "intent": "collect_input",
                "answers": [{"field_key": "note", "value": "continue"}],
            },
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "context_id": "context-1",
        "message_id": "response-message-1",
        "name": None,
        "decision": None,
        "selected_value": None,
        "count": None,
    }
    assert [str(context_id) for context_id, _reply in services.interactions.calls] == [
        "context-1"
    ]


def test_interaction_route_rejects_invalid_request_id_before_application_call() -> None:
    services = _Services()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_application_services] = lambda: services

    response = TestClient(app).post(
        "/api/v1/contexts/context-1/channels/messages/respond",
        headers={
            "X-Request-ID": " ",
            "Idempotency-Key": "interaction-command",
        },
        json={
            "channel_id": "channel-1",
            "reply_to_message_id": "message-1",
            "response": {
                "intent": "collect_input",
                "answers": [{"field_key": "note", "value": "continue"}],
            },
        },
    )

    assert response.status_code == 400
