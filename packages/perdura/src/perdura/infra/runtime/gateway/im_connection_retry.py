"""Transient transport evidence for bounded initial IM acquisition."""

import errno
import socket
import ssl

import httpx
import requests
from perdura.abi.plugin.delivery import DeliveryErrorCategory, ProviderDeliveryError
from websockets.exceptions import InvalidStatus

INITIAL_CONNECT_ATTEMPTS = 4


def transient_connection_failure(error: Exception) -> bool:
    """Read typed evidence through SDK wrappers, preserving user-action refusals."""
    transient = False
    cause: BaseException | None = error
    visited: set[int] = set()
    while isinstance(cause, Exception) and id(cause) not in visited:
        visited.add(id(cause))
        if isinstance(
            cause,
            (
                ssl.SSLError,
                requests.exceptions.SSLError,
                requests.exceptions.ProxyError,
                httpx.ProxyError,
                PermissionError,
                ValueError,
            ),
        ):
            return False
        if isinstance(cause, ProviderDeliveryError):
            return cause.failure.category in {
                DeliveryErrorCategory.TIMEOUT,
                DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                DeliveryErrorCategory.RATE_LIMITED,
            }
        if isinstance(cause, (httpx.HTTPStatusError, InvalidStatus)):
            status = cause.response.status_code
            return status == 429 or 500 <= status < 600
        transient = (
            transient
            or isinstance(
                cause,
                (
                    ConnectionError,
                    TimeoutError,
                    socket.gaierror,
                    httpx.NetworkError,
                    httpx.TimeoutException,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                ),
            )
            or (
                isinstance(cause, OSError)
                and cause.errno
                in {
                    errno.ECONNREFUSED,
                    errno.ECONNRESET,
                    errno.ECONNABORTED,
                    errno.ETIMEDOUT,
                    errno.ENETUNREACH,
                    errno.EHOSTUNREACH,
                }
            )
        )
        cause = cause.__cause__
    return transient
