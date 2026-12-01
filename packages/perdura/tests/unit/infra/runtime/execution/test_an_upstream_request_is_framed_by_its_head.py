"""The egress owner frames an upstream request by what its caller sent.

Each case drives a real owner against an origin that reads its own socket,
on the direct route and through a CONNECT proxy, because both routes rebuild
the request and the framing headers are written below the rebuild.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest
from helpers.http_connect_proxy import http_connect_proxy
from helpers.network_object_admission import endpoint_authority, endpoint_rule
from helpers.wire_recording_origin import RecordedRequest, WireRecordingOrigin
from perdura.abi.execution.network import (
    NetworkHeaders,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority

_CHUNK_TERMINATOR_BYTES = len(b"0\r\n\r\n")
_UPLOAD = (b"first block ", b"second block")


@pytest.fixture
def origin() -> Iterator[WireRecordingOrigin]:
    with WireRecordingOrigin() as running:
        yield running


@asynccontextmanager
async def _authority(
    origin: WireRecordingOrigin,
    route: str,
) -> AsyncIterator[TaskEgressAuthority]:
    permission = endpoint_rule(origin.host, origin.port)
    if route == "direct":
        yield endpoint_authority(
            rules=(permission,),
        )
        return
    async with http_connect_proxy(origin.port) as (proxy_port, _requests):
        yield endpoint_authority(
            rules=(permission,),
            upstream_proxy=TaskEgressUpstreamProxy(
                endpoint=f"http://127.0.0.1:{proxy_port}"
            ),
        )


async def _blocks(blocks: tuple[bytes, ...]) -> AsyncIterator[bytes]:
    for block in blocks:
        yield block


async def _send(
    origin: WireRecordingOrigin,
    route: str,
    method: str,
    *,
    headers: NetworkHeaders = (),
    blocks: tuple[bytes, ...] = (),
) -> RecordedRequest:
    path = f"/{route}-{method.lower()}"
    async with _authority(origin, route) as authority:
        async with authority.open_http(
            NetworkHttpRequestHead(
                method=method,
                url=origin.url(path),
                headers=headers,
            ),
            _blocks(blocks),
        ) as exchange:
            async for _ in exchange.body:
                pass
    return origin.only_request_for(path)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "proxy"])
@pytest.mark.parametrize("method", ["GET", "HEAD", "DELETE"])
async def test_a_request_with_no_body_declares_none(
    origin: WireRecordingOrigin,
    route: str,
    method: str,
) -> None:
    received = await _send(origin, route, method)

    assert received.framing_headers == ()
    assert received.body_wire_bytes == 0


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "proxy"])
@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_an_empty_body_on_a_method_that_carries_one_declares_zero_length(
    origin: WireRecordingOrigin,
    route: str,
    method: str,
) -> None:
    received = await _send(origin, route, method)

    assert received.framing_headers == (("content-length", "0"),)
    assert received.body_wire_bytes == 0


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "proxy"])
async def test_a_declared_length_is_kept_as_the_caller_sent_it(
    origin: WireRecordingOrigin,
    route: str,
) -> None:
    payload = b"".join(_UPLOAD)

    received = await _send(
        origin,
        route,
        "POST",
        headers=(("content-length", str(len(payload))),),
        blocks=_UPLOAD,
    )

    assert received.framing_headers == (("content-length", str(len(payload))),)
    assert received.payload == payload
    assert received.body_wire_bytes == len(payload)


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["direct", "proxy"])
@pytest.mark.parametrize(
    "headers",
    [(), (("transfer-encoding", "chunked"),)],
    ids=["undeclared", "declared-chunked"],
)
async def test_a_streamed_upload_of_unknown_length_goes_out_chunked(
    origin: WireRecordingOrigin,
    route: str,
    headers: NetworkHeaders,
) -> None:
    received = await _send(origin, route, "POST", headers=headers, blocks=_UPLOAD)

    assert received.framing_headers == (("transfer-encoding", "chunked"),)
    assert received.payload == b"".join(_UPLOAD)
    assert received.body_wire_bytes > len(received.payload)


@pytest.mark.anyio
async def test_a_declared_chunked_body_that_yields_nothing_stays_chunked(
    origin: WireRecordingOrigin,
) -> None:
    received = await _send(
        origin,
        "direct",
        "POST",
        headers=(("transfer-encoding", "chunked"),),
    )

    assert received.framing_headers == (("transfer-encoding", "chunked"),)
    assert received.payload == b""
    assert received.body_wire_bytes == _CHUNK_TERMINATOR_BYTES


@pytest.mark.anyio
async def test_an_undeclared_body_whose_first_blocks_are_empty_is_still_sent(
    origin: WireRecordingOrigin,
) -> None:
    received = await _send(
        origin,
        "direct",
        "POST",
        blocks=(b"", *_UPLOAD),
    )

    assert received.payload == b"".join(_UPLOAD)
