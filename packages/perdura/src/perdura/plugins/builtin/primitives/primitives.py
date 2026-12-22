"""Built-in sandbox primitive tools — injected at the top level of the agent namespace.

These tools correspond to the built-in messaging and introspection primitives
that were previously inline closures in the sandbox bootstrap runtime.
"""

from __future__ import annotations

import inspect
import sys
from collections.abc import Mapping

from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.execution.sandbox import ISandboxCtx, SuspendSignal
from perdura.abi.execution.settings_fields import SettingReading
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolResultEmission,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolTier,
)
from perdura.plugins.tool.docs import (
    UNDOCUMENTED_INFO_KIND,
    InfoDoc,
    render_info,
)
from pydantic import TypeAdapter

_SETTINGS_READING = TypeAdapter(dict[str, SettingReading])


@builtin_tool(module="")
class SuspendTool(Tool):
    """Park this agent until a message arrives in the mailbox."""

    contract = tool_contract(
        name="suspend",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"run.suspend"}),
        ),
        description="Park until a wake. With nothing pending, a new message wakes "
        "it, and where no one is answering, the work stops there. Code after it "
        "does not run.",
        signature="await suspend() -> None",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.NONE,
        # suspend is a terminal control-plane op; its sole observable outcome is
        # the task.waiting lifecycle fact. It emits no visible tool_result, so a
        # parked task is never woken by its own suspend acknowledgement.
        result_emission=ToolResultEmission.SUPPRESS,
        result_authority=MessageAuthority.RUNTIME,
        # It changes nothing outside the Run, so its Operation is not a state
        # change to the no-progress limit (kernel/run/no_progress.py).
        effect=ToolEffect.OBSERVE,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> None:
        # The reply is discarded: parking is decided by the Step's own exit, not
        # by this op. The crossing is what matters — it puts the request through
        # the capability chokepoint every syscall passes, so parking stays a
        # permission an Agent can be denied, and it leaves the request in the
        # operation ledger where the Step's history is read.
        await self._ctx.sys_call("run.suspend", {})
        # The verdict is recorded before the raise so that catching the signal
        # cannot un-park the task: it unwinds through the Agent's own frames,
        # where `except BaseException` is legal code.
        self._ctx.record_suspend_request()
        raise SuspendSignal()


@builtin_tool(module="")
class InfoTool(Tool):
    """Return documentation for a tool, handle, concept, or object."""

    contract = tool_contract(
        name="man",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({RunOperation.CANONICAL_CODE.value}),
        ),
        # await man('<module>') shows the whole description. There is no
        # first-paragraph character gate.
        description=(
            "Return documentation for `target`, an exact registered "
            "identifier, not a natural-language query. The page is the output of "
            "the code that asks, as print() would show it, so do not print() or "
            "show() it. "
            "The call await man('<module>') covers every tool and Handle method of that "
            "module. A page longer than that output allows is cut as printed "
            "text is; ask for a narrower target, such as one Handle type or "
            "one method."
        ),
        signature="await man(target: object | str | None = None) -> InfoDoc",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        # The page is something the Agent asked to see, so it is this Step's own
        # output (written below) rather than a Mailbox tool result: that output
        # is the call's sole observable outcome.
        result_emission=ToolResultEmission.SUPPRESS,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        target: object | str | None = None,
    ) -> InfoDoc:
        """Show the page as this Step's output, and return it as an ``InfoDoc``.

        The Step's stdout is the channel ``print`` writes to, so the page is
        bounded by the same display policy and reaches the next Step as the same
        characters ``print(str(doc))`` would show.
        """

        doc = await self._document(target)
        sys.stdout.write(f"{doc}\n")
        return doc

    async def _document(
        self,
        target: object | str | None,
    ) -> InfoDoc:
        """Documentation for one target: the documented page wins over the name.

        A string the documentation snapshot documents renders that page, even
        when the sandbox also binds the same name as an object -- every folded
        module does. Only a string the snapshot does not document is resolved
        in the Agent's namespace, so an Agent's own function keeps its object
        rendering and its provenance. The object itself stays reachable by
        passing it: ``man(browser)`` is a different call.
        """

        if isinstance(target, str):
            documented = render_info(
                target, tool_docs_snapshot=self._ctx.tool_docs_snapshot
            )
            if documented.kind != UNDOCUMENTED_INFO_KIND:
                return documented
            namespace_ref = self._ctx.namespace_ref
            if namespace_ref is not None:
                resolve_public_name = getattr(
                    namespace_ref, "resolve_public_name", None
                )
                if callable(resolve_public_name):
                    resolved = resolve_public_name(target)
                    if resolved is not None:
                        rendered = render_info(
                            resolved,
                            tool_docs_snapshot=self._ctx.tool_docs_snapshot,
                        )
                        if inspect.isfunction(resolved):
                            return await self._append_function_provenance(
                                target, rendered, namespace_ref
                            )
                        return rendered
            return documented
        return render_info(target, tool_docs_snapshot=self._ctx.tool_docs_snapshot)

    async def _append_function_provenance(
        self,
        public_path: str,
        rendered: InfoDoc,
        namespace_ref: object,
    ) -> InfoDoc:
        function_provenance = getattr(namespace_ref, "function_provenance", None)
        if not callable(function_provenance):
            return rendered
        provenance = function_provenance(public_path)
        if provenance is None:
            return rendered
        arguments = {"step_id": str(provenance.last_modified_step_id)}
        if provenance.last_modified_step_id != provenance.created_step_id:
            arguments["created_step_id"] = str(provenance.created_step_id)
        source = await self._ctx.sys_call(
            RunOperation.CANONICAL_CODE.value,
            arguments,
        )
        modified = self._source_label(provenance.last_modified_step_id, source)
        created = modified
        if provenance.last_modified_step_id != provenance.created_step_id:
            original = source.get("defined_at") if isinstance(source, Mapping) else None
            created = self._source_label(provenance.created_step_id, original)
        lines = [str(rendered), "", f"Defined at {created}."]
        if provenance.last_modified_step_id != provenance.created_step_id:
            lines.append(f"Last modified at {modified}.")
        if not isinstance(source, Mapping):
            return rendered.model_copy(update={"text": "\n".join(lines)})
        canonical_code = source.get("canonical_code")
        if not isinstance(canonical_code, str):
            return rendered.model_copy(update={"text": "\n".join(lines)})
        lines.append("")
        lines.append(f"Source as of {modified}:")
        lines.append(canonical_code)
        return rendered.model_copy(update={"text": "\n".join(lines)})

    @staticmethod
    def _source_label(identity: str, source: object) -> str:
        if not isinstance(source, Mapping):
            return f"Step {identity}"
        code_run_id = source.get("code_run_id")
        if isinstance(code_run_id, str):
            label = f"CodeRun {code_run_id}"
            title = source.get("title")
            return label if not isinstance(title, str) else f"{label} ({title})"
        return f"Step {identity}"
