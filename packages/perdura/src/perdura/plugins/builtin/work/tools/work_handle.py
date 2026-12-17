"""Agent capability for one canonical WorkItem in Context-owned WorkState."""

from collections.abc import Generator
from dataclasses import dataclass
from typing import ClassVar

from perdura.abi.execution.current_context import (
    get_sandbox_ctx,
    get_sandbox_ctx_optional,
)
from perdura.abi.execution.work_claim import claim_clauses
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import AVAILABLE, CallableAvailability
from perdura.abi.tool.definition import ToolReturnKind
from perdura.abi.tool.handle import BaseHandle, HandleTool, handle_states
from perdura.abi.tool.registration import builtin_handle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    HandleVectorSummaryProjection,
    ToolEffect,
    ToolGist,
    handle_method_contract,
)
from perdura.plugins.builtin.work.tools import work_handle_tools as _work_tools
from perdura.plugins.builtin.work.tools.work_item_state import (
    WORK_ITEM_ALWAYS_PRESENT,
    WORK_ITEM_STATE_FIELD_DESCRIPTIONS,
    work_item_state,
)
from pydantic import ConfigDict, Field, field_validator


@dataclass(frozen=True, slots=True)
class UnlocatedWorkRef:
    """A cited Message no view bound in this Step holds.

    It keeps the ref's place in ``refs`` and states its id, so a ref
    is never dropped silently.
    """

    message_id: str

    def __repr__(self) -> str:
        return (
            f"<ref message_id={self.message_id!r}: no Mailbox "
            "bound in this Step holds it>"
        )


def _method(
    name: str,
    *,
    description: str,
    signature: str,
    kernel_operation: str,
    effect: ToolEffect = ToolEffect.MUTATE,
    availability: CallableAvailability = AVAILABLE,
) -> HandleMethodSpec:
    return handle_method_contract(
        name,
        description=description,
        signature=signature,
        availability=availability,
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        kernel_ops=frozenset({kernel_operation}),
        effect=effect,
        result_authority=MessageAuthority.RUNTIME,
    )


ABSOLUTE_TIMER_WAIT = " An absolute wall-clock wake is events.source.timer.at then wait that subscription."


@builtin_handle
class WorkItemHandle(BaseHandle):
    """Non-authoritative capability over one WorkItemRecord."""

    model_config = ConfigDict(arbitrary_types_allowed=True, validate_assignment=True)

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="WorkItemHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description=(
            "Durable control surface for one WorkItem. Phase ready means created "
            "and not yet started."
        ),
        visible_prefix="work.item",
        resource_type="work_item",
        identity_fields=("context_id", "work_item_id"),
        custom_methods=(
            _method(
                "start",
                description=(
                    "Start this ready WorkItem, or reopen a completed one for more work. A cancelled WorkItem cannot be started. "
                    "To revise a deliverable you already completed, start this item again and complete with the revised file at the same path."
                ),
                signature="async def start() -> WorkItemHandleStateDict",
                kernel_operation="work.start",
            ),
            _method(
                "complete",
                description=(
                    "Complete this active WorkItem, not the Context goal; the returned phase confirms it. "
                    "files= delivers Work results, one history per path. Changed bytes make the next version. "
                    "To announce the delivery, pass the returned result['attachments'] to files= on the outgoing message. "
                    "title= names what the result is and defaults to the goal; Perdura numbers its versions, "
                    "so the title carries no version number; with no files there is no result. "
                    "Completing states that done_when is now true and runs no check, so call it in the "
                    "block that did the work. If done_when cannot be met, cancel instead of producing "
                    "something only so completion can fire. A WorkItem still holding a registered wait "
                    "is refused: withdraw the wait or let it settle first."
                ),
                signature="async def complete(*, files: list[str] = [], title: str | None = None) -> WorkItemTerminalResultDict",
                kernel_operation="work.complete",
            ),
            _method(
                "update",
                description=(
                    "Change the goal or the done_when sentence of this ready or active WorkItem "
                    "when an observation shows it was wrong; done_when "
                    "follows work.create's rule. "
                    "A change that drops a path or file-name token (such as ~/x, ./x, /x or name.ext) from the prior done_when while that token is still in the goal is refused. Start a completed item before updating it."
                ),
                signature="async def update(*, goal: str | None = None, done_when: str | list[str] | None = None) -> WorkItemHandleStateDict",
                kernel_operation="work.update",
            ),
            _method(
                "cancel",
                description=(
                    "Cancel this ready or active WorkItem. result='abandoned' means it is no longer wanted; result='failed' means every available route was tried without meeting the goal and requires note= describing what you tried and where you got stuck. A completed or cancelled item is returned unchanged.\n\nA condition that may become true later can be waited on instead. The returned phase confirms this item is terminal; cancellation does not complete your goal. Report to the person separately when needed."
                ),
                signature=(
                    "async def cancel(result: Literal['abandoned', 'failed'] = 'abandoned', "
                    "note: str | None = None) -> WorkItemTerminalResultDict"
                ),
                kernel_operation="work.cancel",
            ),
            _method(
                "wait",
                description=(
                    "Register one durable wait, dispatched by protocol: one "
                    "AsyncResultHandle, EventSubscriptionHandle, or "
                    "ReplyAnchorHandle, or a homogeneous collection of "
                    "AsyncResult or EventSubscription Handles. timeout is "
                    "seconds from registration. A line of the waking item's "
                    "gist states wake_reason: handle_ready, matching_message, "
                    "timeout, or refused.\n"
                    "\n"
                    "A ReplyAnchorHandle target is a message Handle you sent, or a communication Mailbox item "
                    "(name=communication.message_posted). cel_condition is "
                    "CEL (Common Expression Language) over `message`, the "
                    "mailbox item (`meta` and `gist`), and is legal only with "
                    "a ReplyAnchorHandle target; it rejects Python's `and`/`or` "
                    "(`&&`/`||` are required), an entirely different grammar "
                    "from the sibling `done_when`, which is one "
                    "natural-language sentence, not code in any language. "
                    "For example, "
                    '`message.meta.name == "communication.message_posted"`.\n'
                    "\n"
                    "A collection waits for every Handle in it and wakes "
                    "once, when the last lands. A Handle cannot be awaited "
                    "twice in one wait. ReplyAnchorHandle collections and mixed "
                    "kinds are refused. If any awaited Handle ends without "
                    "succeeding, the Agent wakes because the wait can no "
                    "longer be satisfied.\n"
                    "\n"
                    "timeout may accompany any kind or stand alone as a "
                    "deadline wait. A call with neither a target nor timeout "
                    "is refused. A deadline that fires first wakes with "
                    "wake_reason=timeout and leaves a message wait "
                    "registered." + ABSOLUTE_TIMER_WAIT + "\n"
                    "\n"
                    "A WorkItem holds one wait: registering this one replaces "
                    "whatever it was holding. To await one more thing, name "
                    "everything in a single call."
                ),
                signature=(
                    "async def wait("
                    "target: AsyncResultHandle | EventSubscriptionHandle | "
                    "ReplyAnchorHandle | "
                    "Sequence[AsyncResultHandle | EventSubscriptionHandle] "
                    "| None = None, "
                    "*, timeout: float | None = None, "
                    "cel_condition: str | None = None) "
                    "-> WorkItemHandleStateDict"
                ),
                kernel_operation="work.register_wait",
            ),
            _method(
                "withdraw",
                description=(
                    "Withdraw this WorkItem's registered wait; its phase stays "
                    "active. This neither claims the awaited "
                    "condition occurred nor ends the WorkItem.\n"
                    "\n"
                    "Use it when the wait no longer earns its place -- its "
                    "deadline is further off than the budget left, or what it "
                    "waited for stopped mattering. The registration is dropped "
                    "and a deadline wait's pending schedule is cancelled with "
                    "it, so a new wait can then be registered. Withdrawing "
                    "when an active item holds no wait is not an error; it returns "
                    "the item's state. complete() asserts done_when without "
                    "evaluating it, so withdrawing skips no condition check."
                ),
                signature="async def withdraw() -> WorkItemHandleStateDict",
                kernel_operation="work.withdraw_wait",
            ),
        ),
        catalog_signed_methods=(
            "start",
            "complete",
            "update",
            "wait",
            "withdraw",
            "cancel",
        ),
        state=HandleStateSpec(
            field_descriptions=WORK_ITEM_STATE_FIELD_DESCRIPTIONS,
            always_present=WORK_ITEM_ALWAYS_PRESENT,
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(display_key="phase"),
                    HandleScalarProjection(display_key="goal", clip=80),
                    HandleScalarProjection(
                        display_key="done_when", clip=80, type_text="list[str]"
                    ),
                    HandleScalarProjection(
                        display_key="wait",
                        source_key="active_wait_display",
                        clip=120,
                    ),
                    HandleVectorSummaryProjection(
                        source_key="ref_displays",
                        display_key="refs",
                        count_key="ref_count",
                        head=3,
                        sep="; ",
                    ),
                    HandleScalarProjection(
                        display_key="result",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        type_text="dict[str, object] | None",
                    ),
                )
            ),
        ),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
    )

    work_item_id: str = Field(frozen=True)
    context_id: str = Field(frozen=True)
    goal: str = ""
    done_when: tuple[str, ...] = ()
    phase: str = "ready"

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...]:
        return claim_clauses(value)

    # The kernel's ref records; `refs` resolves each to what it cites.
    ref_records: tuple[JsonObject, ...] = ()
    ref_displays: tuple[str, ...] = ()
    active_wait: JsonObject | None = None
    # The kernel renders the registered wait where WorkWait is defined and
    # hands the Handle the finished display value beside the structured
    # authority above; nothing on this side formats a wait.
    active_wait_display: str = ""
    result: JsonObject | None = None

    def __await__(self) -> Generator[object, None, JsonObject]:
        if get_sandbox_ctx().execution_mode != "code":
            raise TypeError("Direct WorkItem waiting requires a managed Code runtime")
        return self._await_completion().__await__()

    async def _await_completion(self) -> JsonObject:
        value = await get_sandbox_ctx().sys_call(
            "work.await_completion", self._command_payload()
        )
        self._apply_work_item(value, operation="work.await_completion")
        result = work_item_state(self)
        if isinstance(value, dict) and isinstance(
            message_id := value.get("terminal_message_id"), str
        ):
            result["terminal_message_id"] = message_id
        return result

    def tool_result_data(self) -> dict[str, object]:
        return {
            **self.serialize(),
            "handle_type": type(self).__name__,
            "handle_states": handle_states(self).projection(),
            "operation": "work",
        }

    @property
    def refs(self) -> tuple[object, ...]:
        """The items this WorkItem cites, in the order ``[Handles]`` shows them.

        Each is the ``me.mailbox`` item its recorded coordinate reads,
        so its full content is one attribute away. A ref no bound view holds is an
        ``UnlocatedWorkRef`` in its place.
        """

        ctx = get_sandbox_ctx_optional()
        resolved: list[object] = []
        for record in self.ref_records:
            message_id = str(record.get("message_id") or "")
            item = None if ctx is None else ctx.visible_message(message_id)
            resolved.append(
                item if item is not None else UnlocatedWorkRef(message_id=message_id)
            )
        return tuple(resolved)

    def _command_payload(self, **fields: object) -> JsonObject:
        return validate_json_object_projection(
            {
                "context_id": self.context_id,
                "work_item_id": self.work_item_id,
                **fields,
            },
            location="WorkItemHandle command payload",
        )

    def _apply_work_item(self, result: object, *, operation: str) -> None:
        if not isinstance(result, dict):
            raise RuntimeError(
                f"{operation}: expected a WorkItem view mapping; "
                f"value_type={type(result).__name__!r}"
            )
        result_map = {str(key): value for key, value in result.items()}
        raw_item = result_map.get("work_item", result_map)
        if not isinstance(raw_item, dict):
            raise RuntimeError(
                f"{operation}: response lacks work_item mapping; result={result_map!r}"
            )
        item = {str(key): value for key, value in raw_item.items()}
        self.goal = str(item.get("goal") or self.goal)
        self.done_when = claim_clauses(item.get("done_when"))
        self.phase = str(item.get("phase") or self.phase)
        raw_refs = item.get("ref_records")
        if isinstance(raw_refs, list | tuple):
            self.ref_records = tuple(
                validate_json_object_projection(
                    ref,
                    location="WorkItemHandle refs",
                )
                for ref in raw_refs
                if isinstance(ref, dict)
            )
        raw_wait = item.get("active_wait")
        self.active_wait = (
            validate_json_object_projection(
                raw_wait,
                location="WorkItemHandle active_wait",
            )
            if isinstance(raw_wait, dict)
            else None
        )
        raw_display = item.get("active_wait_display")
        self.active_wait_display = raw_display if isinstance(raw_display, str) else ""
        self.ref_displays = _text_tuple(item.get("ref_displays"))
        raw_result = item.get("result")
        self.result = (
            validate_json_object_projection(raw_result, location="WorkItem result")
            if isinstance(raw_result, dict)
            else None
        )

    start: ClassVar[type[HandleTool]] = _work_tools.start
    complete: ClassVar[type[HandleTool]] = _work_tools.complete
    update: ClassVar[type[HandleTool]] = _work_tools.update
    cancel: ClassVar[type[HandleTool]] = _work_tools.cancel
    wait: ClassVar[type[HandleTool]] = _work_tools.wait
    withdraw: ClassVar[type[HandleTool]] = _work_tools.withdraw


def _text_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return ()
    return tuple(item for item in value if isinstance(item, str))


__all__ = ["UnlocatedWorkRef", "WorkItemHandle"]
