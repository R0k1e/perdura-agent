"""Owner-local JSON persistence for MCP OAuth attempts and grant references."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from pathlib import Path
from threading import RLock

from perdura.app.mcp_oauth_use_cases import McpOAuthAttempt, McpOAuthGrant
from perdura.infra.persistence.security.secrets.secret_io import write_owner_only_text
from perdura.primitive.durable_io import make_directories
from perdura.primitive.json import dump_json, load_json
from pydantic import BaseModel, ConfigDict


class McpOAuthStateDocument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    attempts: tuple[McpOAuthAttempt, ...] = ()
    grants: tuple[McpOAuthGrant, ...] = ()


class JsonFileMcpOAuthStateStore:
    """One owner-local JSON authority for pending attempts and grant refs."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float],
        attempt_ttl_seconds: float = 600.0,
    ) -> None:
        if attempt_ttl_seconds <= 0:
            raise ValueError(
                "JsonFileMcpOAuthStateStore.attempt_ttl_seconds must be positive; "
                f"actual={attempt_ttl_seconds!r}"
            )
        self._path = path
        self._clock = clock
        self._attempt_ttl_seconds = attempt_ttl_seconds
        self._lock = RLock()

    def begin_attempt(
        self,
        *,
        connect_id: str,
        resource: str,
        issuer: str,
        client_id: str,
        scopes: tuple[str, ...],
        code_verifier: str,
        operation_key: str | None = None,
    ) -> McpOAuthAttempt:
        now = self._clock()
        attempt = McpOAuthAttempt(
            attempt_id=secrets.token_urlsafe(24),
            connect_id=connect_id,
            resource=resource,
            issuer=issuer,
            client_id=client_id,
            state=secrets.token_urlsafe(32),
            code_verifier=code_verifier,
            scopes=scopes,
            operation_key=operation_key,
            created_at=now,
            expires_at=now + self._attempt_ttl_seconds,
        )
        with self._lock:
            document = self._read()
            if operation_key is not None:
                existing = next(
                    (
                        item
                        for item in document.attempts
                        if item.operation_key == operation_key
                        and item.connect_id == connect_id
                        and item.expires_at > now
                    ),
                    None,
                )
                if existing is not None:
                    return existing
            next_document = document.model_copy(
                update={
                    "attempts": (
                        *(item for item in document.attempts if item.expires_at > now),
                        attempt,
                    )
                }
            )
            self._write(next_document)
        return attempt

    def consume_attempt(
        self,
        *,
        state: str,
        issuer: str,
    ) -> McpOAuthAttempt:
        now = self._clock()
        with self._lock:
            document = self._read()
            selected = next(
                (
                    item
                    for item in document.attempts
                    if item.state == state and item.expires_at > now
                ),
                None,
            )
            if selected is None:
                raise ValueError(
                    "JsonFileMcpOAuthStateStore.consume_attempt: state is unknown or "
                    f"expired; state={state!r} now={now!r}"
                )
            if selected.issuer != issuer:
                raise ValueError(
                    "JsonFileMcpOAuthStateStore.consume_attempt: issuer mismatch; "
                    f"expected={selected.issuer!r} actual={issuer!r}"
                )
            next_document = document.model_copy(
                update={
                    "attempts": tuple(
                        item
                        for item in document.attempts
                        if item.attempt_id != selected.attempt_id
                    )
                }
            )
            self._write(next_document)
            return selected

    def grant(self, connect_id: str) -> McpOAuthGrant | None:
        with self._lock:
            return next(
                (item for item in self._read().grants if item.connect_id == connect_id),
                None,
            )

    def save_grant(self, grant: McpOAuthGrant) -> None:
        with self._lock:
            document = self._read()
            grants = tuple(
                item for item in document.grants if item.connect_id != grant.connect_id
            )
            self._write(document.model_copy(update={"grants": (*grants, grant)}))

    def remove_grant(self, connect_id: str) -> None:
        with self._lock:
            document = self._read()
            self._write(
                document.model_copy(
                    update={
                        "grants": tuple(
                            item
                            for item in document.grants
                            if item.connect_id != connect_id
                        )
                    }
                )
            )

    def _read(self) -> McpOAuthStateDocument:
        if not self._path.exists():
            return McpOAuthStateDocument()
        raw = load_json(self._path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(
                "JsonFileMcpOAuthStateStore._read: state file must be a JSON object; "
                f"path={self._path!s} actual_type={type(raw).__name__}"
            )
        return McpOAuthStateDocument.model_validate(raw)

    def _write(self, document: McpOAuthStateDocument) -> None:
        make_directories(self._path.parent)
        write_owner_only_text(
            self._path,
            dump_json(document.model_dump(mode="json")),
        )


__all__ = [
    "JsonFileMcpOAuthStateStore",
    "McpOAuthStateDocument",
]
