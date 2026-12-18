"""``me``: the Context that every CodeRun of one resident process runs in.

One object serves every CodeRun of the process. The Host sends the Context's
binding with each CodeRun start and the object takes it before that CodeRun's
code runs, so a parent Channel opened since the last start is already there.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.json import JsonObject
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.infra.runtime.sandbox.context_handles import (
    build_dashboard_handle,
    build_parent_channel_handle,
)
from perdura.kernel.execution.handle_registry import resolve_declared_handle_class
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    StepDashboardHandle,
    StepParentChannelHandle,
)
from perdura.kernel.execution.runtime_context import StepSettingsBinding
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class CodeRunMe:
    """The Context's own Handles, directories and settings, read as ``me``.

    Its Handles are built from the declared Handle types when code first
    reads them, so a CodeRun that never reads them needs none declared.
    """

    def __init__(self, binding: CodeRunContextBinding) -> None:
        self._binding = binding

    def bind(self, binding: CodeRunContextBinding) -> None:
        """Take the Context's binding as of the CodeRun about to start."""

        self._binding = binding

    @property
    def context(self) -> AgentHandle:
        handle = resolve_declared_handle_class("AgentHandle").model_validate(
            {"context_id": self._binding.context_id, "goal": self._binding.goal}
        )
        if not isinstance(handle, AgentHandle):
            raise TypeError("Declared AgentHandle lacks its native Context identity")
        return handle

    @property
    def dashboard(self) -> StepDashboardHandle:
        return build_dashboard_handle(
            str(self._binding.dashboard_channel_id), self._binding.context_id
        )

    @property
    def parent(self) -> StepParentChannelHandle | None:
        return build_parent_channel_handle(self._binding.parent)

    @property
    def workspace(self) -> Path:
        return self._binding.workspace

    @property
    def agentdir(self) -> Path:
        return self._binding.agentdir

    @property
    def userdir(self) -> Path:
        return self._binding.userdir

    @property
    def settings(self) -> StepSettingsBinding:
        return self._binding.settings

    async def history(
        self,
        *,
        limit: int = 20,
        before: str | None = None,
        work_item_id: str | None = None,
    ) -> JsonObject:
        """This Context's exact history, newest first, as ``me.context.history``."""

        page = await self.context.history(
            limit=limit, before=before, work_item_id=work_item_id
        )
        return _JSON_OBJECT.validate_python(page)

    async def capabilities(self) -> JsonObject:
        """The Plugins and applications this Context can use now."""

        return _JSON_OBJECT.validate_python(await self.context.capabilities())

    def __repr__(self) -> str:
        return (
            f"<me context_id={str(self._binding.context_id)!r} "
            f"workspace={str(self.workspace)!r}>"
        )


__all__ = ["CodeRunMe"]
