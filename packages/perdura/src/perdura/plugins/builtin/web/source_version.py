"""Which version of a page was read, and whether the page still has it.

A page states its own version as an ``ETag`` or a ``Last-Modified`` date. One
that states neither has no version, and is never compared. A check is one
conditional request whose body is never read.
"""

from __future__ import annotations

import httpx
from perdura.abi.execution.agent_failure import exception_text
from perdura.abi.execution.network import NetworkEgressPort
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
)
from perdura.plugins.builtin.web.download_egress import DownloadReadEgress
from perdura.plugins.network_httpx import EgressAsyncTransport

_CONDITION = {
    SourceVersionKind.ETAG: ("ETag", "If-None-Match"),
    SourceVersionKind.MODIFIED: ("Last-Modified", "If-Modified-Since"),
}
_GONE = frozenset({404, 410})


class PageVersionUnavailable(Exception):
    """The page could not say whether it still has the version that was read."""


def response_version(response: httpx.Response) -> SourceVersion | None:
    """The version one response states, or None when it states none."""

    for kind, (header, _) in _CONDITION.items():
        value = response.headers.get(header, "").strip()
        if value:
            return SourceVersion(kind=kind, value=value)
    return None


async def current_page_version(
    read: SourceRead, egress: NetworkEgressPort, *, timeout_seconds: float
) -> SourceVersion | None:
    """The version the page has now, or None when the page is gone.

    The answer equals the version read when the page is unchanged.
    """

    version = read.version
    if version is None or version.kind not in _CONDITION:
        raise PageVersionUnavailable("the page stated no version when it was read")
    header, condition = _CONDITION[version.kind]
    try:
        async with (
            httpx.AsyncClient(
                transport=EgressAsyncTransport(DownloadReadEgress(egress)),
                timeout=timeout_seconds,
                follow_redirects=True,
            ) as client,
            client.stream(
                "GET", read.source, headers={condition: version.value}
            ) as response,
        ):
            if response.status_code == httpx.codes.NOT_MODIFIED:
                return version
            if response.status_code in _GONE:
                return None
            if not response.is_success:
                raise PageVersionUnavailable(
                    f"the page answered with status {response.status_code}"
                )
            value = response.headers.get(header, "").strip()
            current = (
                SourceVersion(kind=version.kind, value=value)
                if value
                else response_version(response)
            )
            if current is None:
                raise PageVersionUnavailable("the page no longer states a version")
            return current
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise PageVersionUnavailable(
            f"the page did not answer: {exception_text(error)}"
        ) from error


__all__ = ["PageVersionUnavailable", "current_page_version", "response_version"]
