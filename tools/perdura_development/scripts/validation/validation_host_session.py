"""Isolated Host lifecycle used by real prompt validation."""

from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path
from types import TracebackType

import anyio
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Success

from tools.perdura_development.scripts.validation.temporary_host import (
    HostEnvironment,
    HostFailure,
    ProviderConfiguration,
    TemporaryHost,
)


class ValidationHostSettings(BaseModel):
    """Where and with which model one validation run executes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    output_dir: Path
    repository_root: Path
    provider: ProviderConfiguration
    task_environment_cache: Path
    phase_deadline_seconds: float = 900.0


class ValidationHostSession:
    """One temporary Host for validation, stopped on any exit path."""

    def __init__(self, settings: ValidationHostSettings, *, run_name: str) -> None:
        root = settings.output_dir / run_name
        root.mkdir(parents=True, exist_ok=False)
        self.run_name = run_name
        self.root = root
        self.settings = settings
        self.host = TemporaryHost(
            root=root,
            environment=HostEnvironment.build(
                repository_root=settings.repository_root,
                home=root / "home",
                task_environment_cache=settings.task_environment_cache,
            ),
        )
        self._stack = AsyncExitStack()
        self._client: Client | None = None

    async def __aenter__(self) -> ValidationHostSession:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._detach()
        with anyio.CancelScope(shield=True):
            await self.host.stop()

    async def _attach(self) -> Client:
        if self._client is None:
            self._client = await self._stack.enter_async_context(
                Client.connect(self.host.base_url, token=self.host.token)
            )
        return self._client

    async def _detach(self) -> None:
        self._client = None
        await self._stack.aclose()
        self._stack = AsyncExitStack()

    async def start(self, runtime_overlay: dict[str, object]) -> None:
        await self.host.prepare(self.settings.provider, runtime_overlay)
        await self.host.start()

    async def create_context(self, instructions: str) -> str:
        client = await self._attach()
        created = await client.contexts.create(
            ContextCreateRequest(
                instructions=instructions,
                spec=ContextCreateSpec(
                    model_id=self.settings.provider.model_id,
                    mcp_servers=(),
                ),
            ),
            idempotency_key=IdempotencyKey(
                "prompt-references:" + self.run_name.replace("/", ":")
            ),
        )
        if not isinstance(created, Success):
            raise HostFailure(f"the Host refused the Context: {created!r}")
        return created.unwrap().context_id
