"""Each plane is built once; app creation freezes the Dashboard contract."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from perdura.api.http import app as http_app
from perdura.api.http.app import create_app
from perdura.api.http.router_catalog import HttpPlane
from starlette.applications import Starlette
from starlette.routing import BaseRoute

_REPOSITORY_ROOT = Path(__file__).resolve().parents[5]
_COMMITTED_DOCUMENTS = {
    "/api/v1/openapi.json": "public-v1.json",
    "/ui-api/v1/openapi.json": "ui-v1.json",
    "/ingress/v1/openapi.json": "ingress-v1.json",
    "/bridge/v1/openapi.json": "bridge-v1.json",
    "/host/openapi.json": "host-v1.json",
}


@asynccontextmanager
async def _no_lifespan(_app: Starlette) -> AsyncIterator[None]:
    yield


class _BuildCount:
    def __init__(self) -> None:
        self.planes: list[str] = []

    def __call__(
        self, *, title: str, version: str, routes: Sequence[BaseRoute]
    ) -> dict[str, object]:
        self.planes.append(title)
        return get_openapi(title=title, version=version, routes=routes)


@pytest.fixture
def build_count(monkeypatch: pytest.MonkeyPatch) -> Iterator[_BuildCount]:
    count = _BuildCount()
    http_app.plane_openapi_schema.cache_clear()
    monkeypatch.setattr(http_app, "get_openapi", count)
    yield count
    http_app.plane_openapi_schema.cache_clear()


def _served_documents(application: FastAPI) -> dict[str, object]:
    endpoints = {
        route.path: route.endpoint
        for route in application.routes
        if isinstance(route, APIRoute)
    }
    documents: dict[str, object] = {"/api/v1/openapi.json": application.openapi()}
    for path in tuple(_COMMITTED_DOCUMENTS)[1:]:
        documents[path] = endpoints[path]()
    return documents


def test_two_apps_serve_the_committed_documents_from_one_build_per_plane(
    build_count: _BuildCount,
) -> None:
    first = create_app(lifespan_context=_no_lifespan)
    assert build_count.planes == ["Perdura Dashboard HTTP API"]

    first_documents = _served_documents(first)
    second = create_app(lifespan_context=_no_lifespan)
    second_documents = _served_documents(second)

    assert sorted(build_count.planes) == sorted(
        f"Perdura {plane.value.title()} HTTP API" for plane in HttpPlane
    )
    committed = {
        path: json.loads(
            (_REPOSITORY_ROOT / "schemas" / "openapi" / name).read_text(
                encoding="utf-8"
            )
        )
        for path, name in _COMMITTED_DOCUMENTS.items()
    }
    assert first_documents == committed
    assert second_documents == committed
