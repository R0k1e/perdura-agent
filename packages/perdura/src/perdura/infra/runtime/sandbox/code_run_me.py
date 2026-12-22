"""``me``: the Context that every CodeRun of one resident process runs in.

One object serves every CodeRun of the process. The Host sends the Context's
binding with each CodeRun start and the object takes it before that CodeRun's
code runs, so a parent Channel opened since the last start is already there.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Never

import greenback
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.temporal import render_iso_timestamp
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.catalog import absent_name_statement
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.object_reference import OBJECT_GET, ResolvedObject
from perdura.infra.runtime.sandbox.code_run_context import (
    CONTEXT_READ,
    MAINTAIN,
    CodeRunContext,
    ContextHolder,
)
from perdura.infra.runtime.sandbox.context_handles import (
    build_dashboard_handle,
    build_parent_channel_handle,
)
from perdura.infra.runtime.sandbox.process_state import CURRENT_SUBMISSION_SCOPE
from perdura.kernel.execution.handle_registry import resolve_declared_handle_class
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    StepDashboardHandle,
    StepParentChannelHandle,
)
from perdura.kernel.execution.runtime_context import StepSettingsBinding
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class NotAvailableToCode(AttributeError):
    """Code named a Tool that code does not have."""

    @property
    def agent_sentence(self) -> str:
        return str(self)


class AbsentTool:
    """Stands where a Tool would be and says what to do instead."""

    def __init__(self, statement: str) -> None:
        self._statement = statement

    def __getattr__(self, member: str) -> Never:
        raise NotAvailableToCode(self._statement)

    def __call__(self, *_args: object, **_kwargs: object) -> Never:
        raise NotAvailableToCode(self._statement)


def absent_tools(
    absent: Mapping[str, str], bound: Mapping[str, object]
) -> dict[str, AbsentTool]:
    """Stand-ins for the Tools code does not have, by the name code would use.

    A name below a module that is there is set on that module; the others are
    returned for the namespace.
    """

    roots: dict[str, AbsentTool] = {}
    for name, instead in absent.items():
        stand_in = AbsentTool(absent_name_statement(name, instead))
        parent, _, last = name.rpartition(".")
        root, *path = parent.split(".") if parent else (name,)
        owner = bound.get(root)
        for part in path:
            owner = getattr(owner, part, None)
        if parent and isinstance(owner, ModuleType):
            setattr(owner, last, stand_in)
        elif root not in bound:
            roots.setdefault(root, stand_in)
    return roots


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
    def context_id(self) -> str:
        return str(self._binding.context_id)

    @property
    def endpoint_id(self) -> str:
        return str(context_endpoint_id(self._binding.context_id))

    @property
    def instructions(self) -> str:
        return self._binding.instructions

    @staticmethod
    def _running() -> ContextHolder:
        scope = CURRENT_SUBMISSION_SCOPE.get()
        run = None if scope is None else scope.code_run
        if not isinstance(run, ContextHolder):
            raise RuntimeError("me.context and me.started_at are read inside a CodeRun")
        return run

    @property
    def started_at(self) -> str:
        """When the CodeRun that reads it started, in this Context's timezone."""

        return render_iso_timestamp(
            self._running().started_at, timezone_name=self.settings.user_timezone
        )

    @property
    def context(self) -> CodeRunContext:
        """This CodeRun's own copy of the context lists, read on first use."""

        run = self._running()
        if run.context is None:
            run.context = CodeRunContext(
                _JSON_OBJECT.validate_python(
                    greenback.await_(get_sandbox_ctx().sys_call(CONTEXT_READ, {}))
                )
            )
        return run.context

    def _agent(self) -> AgentHandle:
        handle = resolve_declared_handle_class("AgentHandle").model_validate(
            {
                "context_id": self._binding.context_id,
                "instructions": self._binding.instructions,
            }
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
    def packages(self) -> BaseHandle:
        """The Python packages of this Context's environment."""

        handle = resolve_declared_handle_class("PackagesHandle").model_validate(
            {"context_id": self._binding.context_id}
        )
        if not isinstance(handle, BaseHandle):
            raise TypeError("Declared PackagesHandle is not a Handle")
        return handle

    @property
    def tools(self) -> tuple[str, ...]:
        """The Tools code can call, by the name code calls them with."""

        docs = get_sandbox_ctx().tool_docs_snapshot
        return (
            ()
            if docs is None
            else tuple(sorted(tool.qualified_name for tool in docs.tool_specs))
        )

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
        refs: list[str] | tuple[str, ...] | None = None,
    ) -> JsonObject:
        """This Context's exact records.

        With ``refs`` -- the ``sources`` of context entries -- the records
        those ids name; otherwise recorded execution, newest first.
        """

        if refs:
            return _JSON_OBJECT.validate_python(
                await get_sandbox_ctx().sys_call(
                    ContextHostOperation.HISTORY.value,
                    {"context_id": self.context_id, "refs": [str(ref) for ref in refs]},
                )
            )
        page = await self._agent().history(
            limit=limit, before=before, work_item_id=work_item_id
        )
        return _JSON_OBJECT.validate_python(page)

    async def maintain(self, reason: str) -> JsonObject:
        """Ask for Maintenance; it starts once this Context is free."""

        return _JSON_OBJECT.validate_python(
            await get_sandbox_ctx().sys_call(MAINTAIN, {"reason": reason})
        )

    async def capabilities(self) -> JsonObject:
        """The Plugins and applications this Context can use now."""

        return _JSON_OBJECT.validate_python(
            await get_sandbox_ctx().sys_call(
                ContextHostOperation.CAPABILITIES.value,
                {"context_id": str(self._binding.context_id)},
            )
        )

    def get(self, object_id: str) -> BaseHandle:
        """The Handle of the object one id names: a message, WorkItem, Agent, ...

        A short id carries its kind as a prefix (``m_`` message or card,
        ``w_`` WorkItem, ``a_`` Agent, ``c_`` Channel, ``s_`` subscription);
        an id stored in the older long form resolves too.
        """

        if not isinstance(object_id, str) or not object_id:
            raise TypeError("me.get takes an object id such as 'w_3k9xqa7m2pdt'")
        if is_short_object_id(object_id, ObjectKind.CODE_RUN):
            raise ValueError(
                "me.get does not return CodeRuns: an r_ id names code the model "
                "runs, which the code tool controls"
            )
        resolved = ResolvedObject.model_validate(
            greenback.await_(
                get_sandbox_ctx().sys_call(OBJECT_GET, {"object_id": object_id})
            )
        )
        return resolve_declared_handle_class(resolved.handle_type).model_validate(
            resolved.fields
        )

    def __repr__(self) -> str:
        return (
            f"<me context_id={str(self._binding.context_id)!r} "
            f"workspace={str(self.workspace)!r}>"
        )


__all__ = ["CodeRunMe"]
