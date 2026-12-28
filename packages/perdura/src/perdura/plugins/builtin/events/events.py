"""Agent-visible Events tools backed only by canonical Context Event Commands."""

from __future__ import annotations

import inspect
import os
import re
import textwrap
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import ClassVar, Literal

from perdura.abi.context_observation import UnreadableSubscription
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.current_context import (
    get_sandbox_ctx,
    get_sandbox_ctx_optional,
)
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject, project_boundary_models, validate_json_value
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
    MessageEventSource,
    RuntimeEventSourceSpec,
    SubscriptionName,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
    WorkItemEventSource,
    admit_subscription_name,
    watched_patterns,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.plugin.webhook import (
    WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN,
    first_delivery_scheme_names,
)
from perdura.abi.temporal import admit_instant_epoch_seconds
from perdura.abi.tool.availability import (
    AVAILABLE,
    WORKERS_ONLY,
    CallableAvailability,
)
from perdura.abi.tool.context_history import read_context_history
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    ToolSpec,
    tool_contract,
)
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.object_reference import (
    OBJECT_GET,
    ResolvedObject,
    waited_identity,
)
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.released_call import ReleasedCall
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleProjectionSelect,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolGist,
    ToolTier,
    handle_method_contract,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
)

_REGISTER_OP = "event.register_subscription"
_CANCEL_OP = "event.cancel_subscription"
_RESUME_OP = "event.resume_subscription"
_LIST_OP = "event.list_subscriptions"
_WEBHOOK_REGISTER_OP = "webhook.register"
_WEBHOOK_LIST_OP = "webhook.list"
_WEBHOOK_REMOVE_OP = "webhook.remove"
_OWNED_ENDPOINT_NAME = re.compile(WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN)


class EventSubscriptionView(BaseModel):
    """Public subscription row without exposing the internal event record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: str
    source: RuntimeEventSourceSpec
    action: EventFunctionAction | None
    notify: CodeRunNotify
    status: str
    fire_count: int
    origin: EventSubscriptionOrigin
    name: SubscriptionName = None
    unreadable: str | None = Field(default=None, exclude_if=lambda value: value is None)


# One whose own row is damaged has nothing else to show, as damaged code in
# me.history() has not.
_LISTED: TypeAdapter[EventSubscriptionView | UnreadableSubscription] = TypeAdapter(
    EventSubscriptionView | UnreadableSubscription
)


class SubscriptionResumedView(BaseModel):
    """What a resume left: the subscription fires again, or has nothing left."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal[EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.EXHAUSTED]


@builtin_handle
class EventSubscriptionHandle(BaseHandle):
    contract: ClassVar[HandleSpec] = HandleSpec(
        availability=AVAILABLE,
        released_as={
            "unsubscribe": (
                ReleasedCall(name="events.subscription.unsubscribe"),
                ReleasedCall(name="events.unsubscribe"),
            )
        },
        handle_type="EventSubscriptionHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one durable event subscription.",
        visible_prefix="events.subscription",
        resource_type="event_subscription",
        identity_fields=("subscription_id",),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT, display_key="status"
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="fire_count",
                        type_text="int",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="source",
                        type_text="dict[str, object]",
                    ),
                    HandleScalarProjection(
                        select=HandleProjectionSelect.PRESENT,
                        display_key="action",
                        type_text="dict[str, object]",
                    ),
                )
            )
        ),
        custom_methods=(
            handle_method_contract(
                "unsubscribe",
                description=(
                    "Cancel this subscription; one already cancelled or "
                    "exhausted answers already_ended."
                ),
                signature="async def unsubscribe() -> ControlStatusDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({_CANCEL_OP}),
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "resume",
                description=(
                    "Resume this paused subscription: a timer fires again from "
                    "its next regular time."
                ),
                signature="async def resume() -> SubscriptionResumedDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({_RESUME_OP}),
                result_authority=MessageAuthority.RUNTIME,
            ),
            handle_method_contract(
                "history",
                description=(
                    "List what this subscription's firings ran, the newest "
                    "limit of them; pass next_before as before for older ones. "
                    "An item has fired_message_id, fired_at, status, result and "
                    "error, with the code_run_id and code of its action; "
                    "me.history(refs=[code_run_id]) reads all of one. A firing "
                    "without an action wakes you and ran nothing."
                ),
                signature="async def history(*, limit: int = 50, before: str | None = None) -> dict[str, object]",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({ContextHostOperation.HISTORY.value}),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    subscription_id: str = Field(frozen=True)
    status: str = "active"
    fire_count: int = 0
    # None when the subscription is stored damaged: it can only be ended.
    source: RuntimeEventSourceSpec | None = None
    action: EventFunctionAction | None = None
    notify: CodeRunNotify = CodeRunNotify.ON_FAILURE

    class state(BaseHandle.state):
        async def __call__(self) -> JsonObject:
            ctx = get_sandbox_ctx_optional()
            if ctx is not None and ctx.run_id is None:
                handle = self._handle
                if not isinstance(handle, EventSubscriptionHandle):
                    raise TypeError("Subscription state requires a subscription Handle")
                current = ResolvedObject.model_validate(
                    await ctx.sys_call(
                        OBJECT_GET, {"object_id": handle.subscription_id}
                    )
                )
                self._handle = EventSubscriptionHandle.model_validate(current.fields)
            return await super().__call__()

    class resume(HandleTool):
        async def __call__(self) -> JsonObject:
            raise RuntimeError(
                "EventSubscriptionHandle.resume requires kernel dispatch"
            )

        @classmethod
        def build_handle_method_data(
            cls, handle: object, parsed_args: dict[str, object]
        ) -> dict[str, object]:
            del parsed_args
            if not isinstance(handle, EventSubscriptionHandle) or (
                not handle.subscription_id
            ):
                raise ValueError("EventSubscriptionHandle.resume requires its handle")
            return {"subscription_id": handle.subscription_id}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: object, result: object
        ) -> JsonObject:
            if not isinstance(handle, EventSubscriptionHandle) or not isinstance(
                result, Mapping
            ):
                raise TypeError(
                    "EventSubscriptionHandle.resume received a wrong result"
                )
            return SubscriptionResumedView.model_validate(
                {"status": result.get("status")}
            ).model_dump(mode="json")

    class history(HandleTool):
        async def __call__(
            self, *, limit: int = 50, before: str | None = None
        ) -> JsonObject:
            handle = self._handle
            if not isinstance(handle, EventSubscriptionHandle):
                raise TypeError("history requires a subscription Handle")
            return await read_context_history(
                get_sandbox_ctx().context_id,
                limit=limit,
                before=before,
                subscription_id=handle.subscription_id,
            )

    class unsubscribe(HandleTool):
        async def __call__(self) -> JsonObject:
            raise RuntimeError(
                "EventSubscriptionHandle.unsubscribe requires kernel dispatch"
            )

        @classmethod
        def build_handle_method_data(
            cls, handle: object, parsed_args: dict[str, object]
        ) -> dict[str, object]:
            del parsed_args
            if not isinstance(handle, EventSubscriptionHandle) or (
                not handle.subscription_id
            ):
                raise ValueError(
                    "EventSubscriptionHandle.unsubscribe requires an active handle"
                )
            return {"subscription_id": handle.subscription_id}

        @classmethod
        def finalize_handle_method_result(
            cls, handle: object, result: object
        ) -> JsonObject:
            if not isinstance(handle, EventSubscriptionHandle):
                raise TypeError(
                    "EventSubscriptionHandle.unsubscribe received wrong handle type"
                )
            return _cancellation_status(result)


def _cancellation_status(result: object) -> JsonObject:
    """What one cancel-subscription reply left: cancelled, or ended before it."""

    if isinstance(result, Mapping) and result.get("cancelled") is False:
        return control_status(ControlState.ALREADY_ENDED)
    return control_status(ControlState.CANCELLED)


@builtin_tool(module="events")
class ListSubscriptionsTool(Tool):
    contract = tool_contract(
        name="list_subscriptions",
        availability=AVAILABLE,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_LIST_OP}),
        ),
        description=(
            "List this Context's subscriptions as rows; "
            "me.get(row['subscription_id']) returns a row's Handle. A row with "
            "only subscription_id and unreadable is stored damaged."
        ),
        signature=("await events.list_subscriptions() -> list[EventSubscriptionDict]"),
        # CAT-002: events and its sub-modules are a name-only catalog entry,
        # resolved via man('events') -- the tool's name stays visible.
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> list[JsonObject]:
        result = await self._ctx.sys_call(_LIST_OP, {})
        if not isinstance(result, list):
            raise TypeError("events.list_subscriptions expected a list result")
        return [
            _LISTED.validate_python(item).model_dump(mode="json") for item in result
        ]


def event_function_action(action: object) -> EventFunctionAction:
    """Read an action function's registered form: its name and definition.

    Each firing uses this definition with the Agent's current globals.
    """

    if not callable(action) or not inspect.iscoroutinefunction(action):
        raise TypeError(
            "events.subscribe: action must be an async def function taking the "
            "event, or None to be woken at each firing."
        )
    name = getattr(action, "__name__", "")
    if name == "<lambda>":
        raise TypeError("events.subscribe: action must be an async def, not a lambda.")
    if getattr(action, "__qualname__", name) != name:
        raise TypeError(
            "events.subscribe: action must be defined at the top level of your "
            "code, not inside another function or class."
        )
    try:
        code = textwrap.dedent(inspect.getsource(action))
    except (OSError, TypeError) as error:
        raise ValueError(
            f"events.subscribe: the source of {name} cannot be read, so it "
            "cannot run again later; define it with async def in your code."
        ) from error
    return EventFunctionAction(name=name, code=code)


@builtin_tool(module="events")
class SubscribeTool(Tool):
    contract = tool_contract(
        name="subscribe",
        availability=AVAILABLE,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_REGISTER_OP}),
        ),
        description=(
            "Subscribe to source, returning its EventSubscriptionHandle at once. "
            "A firing runs action(event) in the background. Only timers run "
            "one action at a time. While it runs, one further tick waits and "
            "the rest skip the action. Other sources run each action, including "
            "while earlier ones wait. "
            "notify says when its end, or that of a call it leaves "
            "running, wakes you: always, on_failure or never. "
            "With action=None, each firing wakes you with the event instead. "
            "name is a short label in the person's language. A file source "
            "outside me.workspace and me.agentdir asks for approval here."
        ),
        signature=(
            "await events.subscribe(source: TimerAtSource | TimerCronSource | "
            "TimerEverySource | WebhookEventSource | FileEventSource | "
            "WorkItemEventSource | MessageEventSource, action: Callable[[dict], Awaitable[object]] | "
            "None = None, *, notify: Literal['always', 'on_failure', 'never'] = 'on_failure', "
            "name: str | None = None) "
            "-> EventSubscriptionHandle"
        ),
        # CAT-002: events is a name-only catalog entry, resolved via
        # man('events').
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="EventSubscriptionHandle",
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        source: RuntimeEventSourceSpec,
        action: Callable[..., object] | None = None,
        *,
        notify: str = CodeRunNotify.ON_FAILURE.value,
        name: str | None = None,
    ) -> EventSubscriptionHandle:
        admitted_name = admit_subscription_name(name)
        function = None if action is None else event_function_action(action)
        payload: dict[str, object] = {
            "source": source.model_dump(mode="json"),
            "action": None if function is None else function.model_dump(mode="json"),
            "notify": CodeRunNotify(notify).value,
        }
        if admitted_name is not None:
            payload["name"] = admitted_name
        result = await self._ctx.sys_call(_REGISTER_OP, payload)
        if not isinstance(result, dict):
            raise TypeError("events.subscribe expected an object result")
        subscription_id = str(result.get("subscription_id") or "")
        if not subscription_id:
            raise ValueError("events.subscribe returned no subscription_id")
        return EventSubscriptionHandle(
            subscription_id=subscription_id,
            source=TypeAdapter(RuntimeEventSourceSpec).validate_python(
                result.get("source", payload["source"])
            ),
            action=function,
            notify=CodeRunNotify(result.get("notify", payload["notify"])),
        )


def _constructor_contract(
    name: str,
    signature: str,
    description: str,
    *,
    availability: CallableAvailability = WORKERS_ONLY,
) -> ToolSpec:
    # The only-describe fact (this returns a value that takes effect once
    # passed to events.subscribe) is stated once, on the events module
    # summary (events/docs.py), rather than on each constructor (CAP-011).
    return tool_contract(
        name=name,
        availability=availability,
        execution=CallableExecutionSpec(kind=CallableExecutionKind.PURE_CONSTRUCTOR),
        description=description,
        signature=signature,
        # DISCLOSURE-RULES-001 V1 (compound-call binding): every one of these
        # constructors builds the source argument of events.subscribe, so
        # their own tier tracks events.subscribe's. events.subscribe is a
        # name-only catalog entry (CAT-002), so the constructors are
        # name-only too.
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )


class _ConstructorTool(Tool):
    contract: ClassVar[ToolSpec]


@builtin_tool(module="events.source")
class WorkItemSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "work_item",
        "events.source.work_item(work_item: WorkItemHandle | str) -> WorkItemEventSource",
        "Fire once when this Context's WorkItem completes, fails or is cancelled.",
    )

    def __call__(self, work_item: object) -> WorkItemEventSource:
        work_item_id = getattr(work_item, "work_item_id", work_item)
        return WorkItemEventSource.model_validate({"work_item_id": work_item_id})


@builtin_tool(module="events.source")
class MessageSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "messages",
        "events.source.messages(*, channel: ChannelHandle | str | None = None, sender: AgentHandle | str | None = None, reply_to: object | None = None) -> MessageEventSource",
        "The messages this Agent receives on channel, from sender, or answering "
        "reply_to (a card or message Handle or its id). A matching message runs "
        "the action instead of waking you; raise NeedsDecision in the action to "
        "hand it to you.",
        availability=AVAILABLE,
    )

    def __call__(
        self,
        *,
        channel: object | None = None,
        sender: object | None = None,
        reply_to: object | None = None,
    ) -> MessageEventSource:
        channel_id = getattr(channel, "channel_id", channel)
        agent_id = getattr(sender, "context_id", None)
        return MessageEventSource(
            channel=None if channel_id is None else str(channel_id),
            sender=context_endpoint_id(str(agent_id))
            if agent_id is not None
            else None
            if sender is None
            else str(sender),
            reply_to=None if reply_to is None else waited_identity(reply_to),
        )


@builtin_tool(module="events.source.timer")
class TimerAfterSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "after",
        "events.source.timer.after(seconds: float) -> TimerEverySource",
        "Fire once, seconds from now: every(seconds, max_fires=1).",
    )

    def __call__(self, seconds: float) -> TimerEverySource:
        return TimerEverySource(seconds=seconds, max_fires=1)


@builtin_tool(module="events.source.timer")
class TimerEverySourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "every",
        "events.source.timer.every(seconds: float, *, max_fires: int | None = None) -> TimerEverySource",
        "Fire each time seconds pass, until cancelled or max_fires times.",
    )

    def __call__(
        self, seconds: float, *, max_fires: int | None = None
    ) -> TimerEverySource:
        return TimerEverySource(seconds=seconds, max_fires=max_fires)


@builtin_tool(module="events.source.timer")
class TimerAtSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "at",
        "events.source.timer.at(fire_at: float | str | datetime) -> TimerAtSource",
        "Fire once at fire_at: epoch seconds, an ISO-8601 string with a UTC "
        'offset (an item\'s meta["at"] is one), or a datetime with a tzinfo; a '
        "naive value is refused. A time the Requester states counts from the "
        'triggering item\'s meta["at"] (or me.started_at) in '
        "me.settings.user_timezone.",
    )

    def __call__(self, fire_at: float | str | datetime) -> TimerAtSource:
        return TimerAtSource(
            fire_at=admit_instant_epoch_seconds(fire_at, parameter="fire_at"),
        )


@builtin_tool(module="events.source.timer")
class TimerCronSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "cron",
        "events.source.timer.cron(cron_expr: str, *, timezone_name: str | None = None, max_fires: int | None = None) -> TimerCronSource",
        "Fire at each time cron_expr names in timezone_name (UTC when None; "
        "the person's is me.settings.user_timezone), until cancelled or "
        "max_fires times.",
    )

    def __call__(
        self,
        cron_expr: str,
        *,
        timezone_name: str | None = None,
        max_fires: int | None = None,
    ) -> TimerCronSource:
        return TimerCronSource(
            cron_expr=cron_expr,
            timezone_name=timezone_name,
            max_fires=max_fires,
        )


@builtin_tool(module="events.source.file")
class FileWatchSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "watch",
        "events.source.file.watch(paths: list[str], *, changes: list[str] | None = None, recursive: bool = True) -> FileEventSource",
        "Build a file watch source. Relative patterns watch your own "
        "workspace (for the person's files, use an absolute or '~' path). Absolute or '~' "
        "patterns watch one directory anywhere, such "
        "as a folder the user named: '~/inbox/exports/*.csv' watches the csv "
        "entries of ~/inbox/exports, and '~/inbox/exports' or '~/inbox/exports/' "
        "every entry. A "
        "fired path is relative to "
        "the watched directory, and reading the file is decided like any "
        "other read of that path. A created or modified file fires once it "
        "has stopped changing, so a file that keeps growing, such as a log, does "
        "not fire until it stops. changes accepts created, modified and deleted; "
        "omit it for all three.",
    )

    def __call__(
        self,
        paths: list[str],
        *,
        changes: list[str] | None = None,
        recursive: bool = True,
    ) -> FileEventSource:
        # Agent-supplied arguments reach this callable unvalidated, so they are
        # handed to the model untouched: coercing them here (``tuple(paths)``)
        # would silently explode a bare string into one path per character.
        # A path object among them becomes its path text, as it does for every
        # other call that takes a path.
        path_texts = project_boundary_models(paths)
        fields: dict[str, object] = {"paths": path_texts, "recursive": recursive}
        texts = path_texts if isinstance(path_texts, list) else []
        patterns = tuple(path for path in texts if isinstance(path, str))
        if patterns and len(patterns) == len(texts):
            directory, entries = watched_patterns(patterns)
            if directory is not None:
                fields = {
                    **fields,
                    "directory": os.path.expanduser(directory),
                    "paths": entries,
                }
        if changes is not None:
            fields = {**fields, "changes": changes}
        return FileEventSource.model_validate(fields)


@builtin_tool(module="events.source")
class WebhookSourceTool(_ConstructorTool):
    contract = _constructor_contract(
        "webhook",
        "events.source.webhook(endpoint_id: str, *, condition: str | None = None) "
        "-> WebhookEventSource",
        "Build a webhook source over an endpoint this Context registered with "
        "events.webhook.register, with an optional CEL condition over "
        "'webhook.event_name', 'webhook.allowed_headers' and 'webhook.payload'; "
        "a delivery for which it is false does not fire.",
    )

    def __call__(
        self,
        endpoint_id: str,
        *,
        condition: str | None = None,
    ) -> WebhookEventSource:
        return WebhookEventSource(
            endpoint_id=endpoint_id,
            condition=None if condition is None else CelCondition(expression=condition),
        )


class WebhookSendsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    header: str
    value: str


class WebhookEndpointView(BaseModel):
    """Public webhook endpoint row returned by register and list."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: str
    name: str
    url: str
    verify: str
    sends: WebhookSendsView
    secret: OpaqueSecretRef | None
    secret_generated: bool
    registered_at: str
    subscriptions: int


def _webhook_endpoint_row(result: object) -> JsonObject:
    if not isinstance(result, Mapping):
        raise TypeError("events.webhook expected an object result")
    return WebhookEndpointView.model_validate(result).model_dump(mode="json")


@builtin_tool(module="events.webhook")
class RegisterWebhookEndpointTool(Tool):
    contract = tool_contract(
        name="register",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_WEBHOOK_REGISTER_OP}),
        ),
        description=(
            "Register a deliver-only webhook endpoint this Context owns. verify is "
            f"one of {', '.join(first_delivery_scheme_names())}. secret= is an "
            "OpaqueSecretRef already bound at Context or Instance scope, or omitted "
            "so Perdura generates one. The result's secret is a reference; the "
            "value is never returned. A public address must first be configured by the person in settings."
        ),
        signature=(
            "await events.webhook.register(name: str, *, verify: str = 'hmac', "
            "secret: OpaqueSecretRef | None = None, endpoint_id: str | None = None) -> WebhookEndpointDict"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        name: str,
        *,
        verify: str = "hmac",
        secret: object | None = None,
        endpoint_id: str | None = None,
    ) -> JsonObject:
        if not isinstance(name, str) or _OWNED_ENDPOINT_NAME.fullmatch(name) is None:
            raise ValueError(
                "webhook.register: name must be 1 to 40 lowercase letters, "
                "digits or hyphens, starting with a letter or digit."
            )
        if not isinstance(verify, str) or not verify.strip():
            raise ValueError(
                "webhook.register: verify must be a non-empty scheme name."
            )
        arguments: JsonObject = {"name": name, "verify": verify}
        if endpoint_id is not None:
            arguments["endpoint_id"] = endpoint_id
        if secret is not None:
            arguments["secret"] = validate_json_value(
                secret, location="events.webhook.register.secret"
            )
        result = await self._ctx.sys_call(_WEBHOOK_REGISTER_OP, arguments)
        return _webhook_endpoint_row(result)


@builtin_tool(module="events.webhook")
class ListWebhookEndpointsTool(Tool):
    contract = tool_contract(
        name="list",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_WEBHOOK_LIST_OP}),
        ),
        description=(
            "List the webhook endpoints this Context owns. Each row is the same "
            "shape register returns; the secret field is a reference."
        ),
        signature="await events.webhook.list() -> list[WebhookEndpointDict]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> list[JsonObject]:
        result = await self._ctx.sys_call(_WEBHOOK_LIST_OP, {})
        if not isinstance(result, list):
            raise TypeError("events.webhook.list expected a list result")
        return [_webhook_endpoint_row(item) for item in result]


@builtin_tool(module="events.webhook")
class RemoveWebhookEndpointTool(Tool):
    contract = tool_contract(
        name="remove",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_WEBHOOK_REMOVE_OP}),
        ),
        description=(
            "Remove one webhook endpoint this Context owns. Refused while an active "
            "subscription of this Context names it. An id no Context holds and an id "
            "another Context holds are the same not-found refusal."
        ),
        signature=(
            "await events.webhook.remove(endpoint_id: str) -> ControlStatusDict"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, endpoint_id: str) -> JsonObject:
        if not isinstance(endpoint_id, str) or not endpoint_id.strip():
            raise ValueError("webhook.remove: endpoint_id must be non-empty text.")
        result = await self._ctx.sys_call(
            _WEBHOOK_REMOVE_OP, {"endpoint_id": endpoint_id}
        )
        if isinstance(result, Mapping):
            return control_status(ControlState(str(result.get("status") or "closed")))
        return control_status(ControlState.CLOSED)


__all__ = [
    "EventSubscriptionHandle",
    "EventSubscriptionView",
    "FileWatchSourceTool",
    "ListSubscriptionsTool",
    "ListWebhookEndpointsTool",
    "MessageSourceTool",
    "RegisterWebhookEndpointTool",
    "RemoveWebhookEndpointTool",
    "SubscribeTool",
    "SubscriptionResumedView",
    "TimerAfterSourceTool",
    "TimerAtSourceTool",
    "TimerCronSourceTool",
    "TimerEverySourceTool",
    "WebhookEndpointView",
    "WebhookSourceTool",
    "WorkItemSourceTool",
    "event_function_action",
]
