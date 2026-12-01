"""Normalization utilities for webhook ingress headers/payload."""

from __future__ import annotations


def normalize_runtime_headers(
    headers: dict[str, str],
    content_type: str,
) -> dict[str, str]:
    return {
        "authorization": headers.get("authorization", ""),
        "x-line-signature": headers.get("x-line-signature", ""),
        "x-hub-signature-256": headers.get("x-hub-signature-256", ""),
        "x-webhook-signature": headers.get("x-webhook-signature", ""),
        "x-gitlab-token": headers.get("x-gitlab-token", ""),
        "x-telegram-bot-api-secret-token": headers.get(
            "x-telegram-bot-api-secret-token", ""
        ),
        "x-event-name": headers.get("x-event-name", ""),
        "x-github-event": headers.get("x-github-event", ""),
        "x-github-delivery": headers.get("x-github-delivery", ""),
        "x-webhook-delivery": headers.get("x-webhook-delivery", ""),
        "x-perdura-delivery-id": headers.get("x-perdura-delivery-id", ""),
        "content-type": content_type,
    }


__all__ = ["normalize_runtime_headers"]
