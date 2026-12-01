"""Shared OpenAPI response metadata for non-JSON HTTP representations."""

from collections.abc import Mapping
from typing import Any

from perdura.contracts.public.problem import RemoteProblemEnvelope

# Type-boundary rationale: Every Any below is confined to FastAPI's externally-defined OpenAPI
# response-metadata mapping; application payloads remain typed Pydantic models.
BINARY_RESPONSE_DOCUMENTATION: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Binary file content.",
        "content": {
            "application/octet-stream": {
                "schema": {"type": "string", "format": "binary"}
            }
        },
    }
}

TEXT_RESPONSE_DOCUMENTATION: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "Plain text response.",
        "content": {"text/plain": {"schema": {"type": "string"}}},
    }
}

APPLICATION_PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {
        "description": "Application boundary problem.",
        "model": RemoteProblemEnvelope,
    }
    for status in (400, 401, 403, 404, 409, 429, 500, 503, 504)
}
APPLICATION_PROBLEM_RESPONSES["4XX"] = {
    "description": "Canonical client problem; request validation uses HTTP 400.",
    "model": RemoteProblemEnvelope,
}


def sse_response_documentation(
    schema_name: str,
) -> dict[int | str, dict[str, Any]]:
    return {
        200: {
            "description": "Server-sent event stream.",
            "content": {
                "text/event-stream": {
                    "schema": {"$ref": f"#/components/schemas/{schema_name}"}
                }
            },
        }
    }


def binary_download_documentation(
    *,
    media_type: str,
    description: str,
    headers: Mapping[str, str],
) -> dict[int | str, dict[str, Any]]:
    """Document a binary download served under its own media type."""
    return {
        200: {
            "description": description,
            "content": {media_type: {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                name: {"description": header_description, "schema": {"type": "string"}}
                for name, header_description in headers.items()
            },
        }
    }


__all__ = [
    "APPLICATION_PROBLEM_RESPONSES",
    "BINARY_RESPONSE_DOCUMENTATION",
    "TEXT_RESPONSE_DOCUMENTATION",
    "binary_download_documentation",
    "sse_response_documentation",
]
