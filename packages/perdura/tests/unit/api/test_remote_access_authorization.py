from __future__ import annotations

import pytest
from fastapi import HTTPException
from perdura.api.http.deps import get_local_remote_access_mutation_context
from starlette.requests import Request


def test_funnel_transport_cannot_mutate_remote_access() -> None:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/ui-api/v1/backend/remote-access/enable",
            "raw_path": b"/ui-api/v1/backend/remote-access/enable",
            "query_string": b"",
            "headers": [],
            "scheme": "https",
            "server": ("backend.example.ts.net", 443),
            "client": ("203.0.113.10", 50000),
        }
    )
    request.state.principal_id = "local:operator"
    request.state.transport_kind = "funnel"
    with pytest.raises(HTTPException) as failure:
        get_local_remote_access_mutation_context(request, "mutation-1")
    assert failure.value.status_code == 403
    assert failure.value.detail["code"] == "forbidden"
