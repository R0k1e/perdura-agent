"""Agent-visible Events tools backed only by canonical Context Event Commands."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import datetime
from typing import ClassVar, Literal

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject, project_boundary_models, validate_json_value
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.events import (
    EventActionSpec,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    FileEventSource,
    MsgActionSpec,
    RuntimeEventSourceSpec,
    SpawnActionSpec,
    SubscriptionName,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WebhookEventSource,
    admit_subscription_name,
    watched_patterns,
)
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.plugin.webhook import (
    WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN,
    first_delivery_scheme_names,
)
from perdura.abi.temporal import admit_instant_epoch_seconds
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    ToolSpec,
    tool_contract,
)
from perdura.abi.tool.handle import BaseHandle, HandleTool
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.shell_arguments import (
    DEFAULT_SHELL_TIMEOUT_SECONDS,
    SHELL_SPAWN_PARAMETERS,
    SHELL_SPAWN_SECRET_INPUTS,
    bind_shell_spawn,
)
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
_HISTORY_OP = "event.subscription_history"
_WEBHOOK_REGISTER_OP = "webhook.register"
_WEBHOOK_LIST_OP = "webhook.list"
_WEBHOOK_REMOVE_OP = "webhook.remove"
_OWNED_ENDPOINT_NAME = re.compile(WEBHOOK_OWNED_ENDPOINT_NAME_PATTERN)


class EventSubscriptionView(BaseModel):
    """Public subscription row without exposing the internal event record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: str
    source: RuntimeEventSourceSpec
    action: EventActionSpec
    status: str
    fire_count: int
    origin: EventSubscriptionOrigin
    name: SubscriptionName = None


class SubscriptionResumedView(BaseModel):
    """What a resume left: the subscription fires again, or has nothing left."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal[EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.EXHAUSTED]


@builtin_handle
class EventSubscriptionHandle(BaseHandle):
    contract: ClassVar[HandleSpec] = HandleSpec(
        availability=WORKERS_ONLY,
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
                    "Resume this paused subscription: it fires again from its next "
                    "regular time, with its count of failed runs back at zero."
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
                description="Read the runs of this spawn subscription in firing order; a msg subscription has none.",
                signature="async def history(*, limit: int = 50) -> list[ShellInvocationHandle]",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({_HISTORY_OP}),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    subscription_id: str = Field(frozen=True)
    status: str = "active"
    fire_count: int = 0
    source: RuntimeEventSourceSpec
    action: EventActionSpec

    class history(HandleTool):
        async def __call__(self, *, limit: int = 50) -> list[BaseHandle]:
            handle = self._handle
            if not isinstance(handle, EventSubscriptionHandle):
                raise TypeError("Event history requires its subscription Handle")
            ctx = get_sandbox_ctx()
            result = await ctx.sys_call(
                _HISTORY_OP, {"subscription_id": handle.subscription_id, "limit": limit}
            )
            if not isinstance(result, list):
                raise TypeError("Event history requires a list of committed Handles")
            return [
                ctx.restore_local_handle(HandleResultRef.model_validate(item))
                for item in result
            ]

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
class UnsubscribeTool(Tool):
    contract = tool_contract(
        name="unsubscribe",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_CANCEL_OP}),
        ),
        description=(
            "Cancel one of this Context's subscriptions by the subscription_id of "
            "its events.list_subscriptions() row, as "
            "EventSubscriptionHandle.unsubscribe() does."
        ),
        signature=(
            "await events.unsubscribe(subscription_id: str) -> ControlStatusDict"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, subscription_id: str) -> JsonObject:
        if not isinstance(subscription_id, str) or not subscription_id.strip():
            raise ValueError(
                "events.unsubscribe: subscription_id must be the non-empty str a "
                "row of events.list_subscriptions() carries."
            )
        result = await self._ctx.sys_call(
            _CANCEL_OP, {"subscription_id": subscription_id}
        )
        return _cancellation_status(result)


@builtin_tool(module="events")
class ListSubscriptionsTool(Tool):
    contract = tool_contract(
        name="list_subscriptions",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_LIST_OP}),
        ),
        description="List this Context's subscriptions as rows, not Handles.",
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
            EventSubscriptionView.model_validate(item).model_dump(mode="json")
            for item in result
        ]


# The sentence of events.subscribe that parks on a WorkItem.
SUBSCRIBE_WORK_ITEM_WAIT = (
    " To wait for its next firing, or for an item saying its firings were "
    "missed, pass the Handle to await item.wait(subscription) on a WorkItem you "
    "hold, then await suspend()."
)


@builtin_tool(module="events")
class SubscribeTool(Tool):
    contract = tool_contract(
        name="subscribe",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_REGISTER_OP}),
        ),
        description=(
            "Register one source and action, returning its EventSubscriptionHandle "
            "at once. name is a short label in the person's language and changes "
            "nothing else. A file source outside me.workspace and me.agentdir asks "
            f"for approval here.{SUBSCRIBE_WORK_ITEM_WAIT}"
        ),
        signature=(
            "await events.subscribe(*, source: TimerAtSource | "
            "TimerCronSource | TimerEverySource | WebhookEventSource | "
            "FileEventSource, "
            "action: MsgActionSpec | SpawnActionSpec, "
            "name: str | None = None) -> "
            "EventSubscriptionHandle"
        ),
        # CAT-002: events is a name-only catalog entry, resolved via
        # man('events').
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="EventSubscriptionHandle",
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=tuple(
            spec.model_copy(
                update={
                    "path": "action.call.env.*.1"
                    if spec.path == "env"
                    else "action.call.input",
                    "reference_only": True,
                }
            )
            for spec in SHELL_SPAWN_SECRET_INPUTS
        ),
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        *,
        source: RuntimeEventSourceSpec,
        action: MsgActionSpec | SpawnActionSpec,
        name: str | None = None,
    ) -> EventSubscriptionHandle:
        admitted_name = admit_subscription_name(name)
        action_data = action.model_dump(mode="json")
        payload: dict[str, object] = {
            "source": source.model_dump(mode="json"),
            "action": action_data,
        }
        if admitted_name is not None:
            payload["name"] = admitted_name
        result = await self._ctx.sys_call(_REGISTER_OP, payload)
        if not isinstance(result, dict):
            raise TypeError("events.subscribe expected an object result")
        subscription_id = str(result.get("subscription_id") or "")
        if not subscription_id:
            raise ValueError("events.subscribe returned no subscription_id")
        committed_source = TypeAdapter(RuntimeEventSourceSpec).validate_python(
            result.get("source", source.model_dump(mode="json"))
        )
        committed_action = TypeAdapter(EventActionSpec).validate_python(
            result.get("action", action_data)
        )
        return EventSubscriptionHandle(
            subscription_id=subscription_id,
            source=committed_source,
            action=committed_action,
        )


def _constructor_contract(
    name: str,
    signature: str,
    description: str,
) -> ToolSpec:
    # The only-describe fact (this returns a value that takes effect once
    # passed to events.subscribe) is stated once, on the events module
    # summary (events/docs.py), rather than on each constructor (CAP-011).
    return tool_contract(
        name=name,
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(kind=CallableExecutionKind.PURE_CONSTRUCTOR),
        description=description,
        signature=signature,
        # DISCLOSURE-RULES-001 V1 (compound-call binding): every one of these
        # eight constructors builds a required argument of events.subscribe, so
        # their own tier tracks events.subscribe's. events.subscribe is a
        # name-only catalog entry (CAT-002), so all eight constructors are
        # name-only too.
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )


class _ConstructorTool(Tool):
    contract: ClassVar[ToolSpec]


@builtin_tool(module="events.action")
class MsgActionBuilderTool(_ConstructorTool):
    contract = _constructor_contract(
        "msg",
        "events.action.msg(text: str) -> MsgActionSpec",
        "Build an action that delivers one event.fired item at each firing, with "
        "text in its gist; await man('event.fired') describes the item.",
    )

    def __call__(self, text: str) -> MsgActionSpec:
        return MsgActionSpec(text=text)


@builtin_tool(module="events.action")
class SpawnActionBuilderTool(_ConstructorTool):
    contract = _constructor_contract(
        "spawn",
        f"events.action.spawn({SHELL_SPAWN_PARAMETERS}) -> SpawnActionSpec",
        "Run command at each timer firing in a fresh shell session in your "
        "workspace, with the arguments ShellSessionHandle.spawn takes; only files "
        "carry over between runs. A firing that comes while a run is in progress "
        "waits for it, and further ones are skipped, though they count toward "
        "max_fires. A run that delivers an item delivers its own shell result: "
        "its gist has subscription_id, fired_at, pause_reason "
        "(consecutive_failures, outcome_unknown or None), result {exit_code, "
        "stdout, stderr} or error, and on the last run subscription_ended: True "
        "with subscription, the Handle whose history() reads every run.",
    )

    def __call__(
        self,
        command: list[str],
        timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
        env: dict[str, str | OpaqueSecretRef] | None = None,
        input: str | OpaqueSecretRef | None = None,
    ) -> SpawnActionSpec:
        return SpawnActionSpec(
            call=bind_shell_spawn(
                {"command": command, "timeout": timeout, "env": env, "input": input}
            )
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
        "events.source.timer.every(seconds: float, *, max_fires: int) -> TimerEverySource",
        "Fire each time seconds pass, at most max_fires times; max_fires is a positive int.",
    )

    def __call__(self, seconds: float, *, max_fires: int) -> TimerEverySource:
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
        "events.source.timer.cron(cron_expr: str, *, timezone_name: str | None = None, max_fires: int) -> TimerCronSource",
        "Fire at each time cron_expr names, in timezone_name (UTC when None), at "
        "most max_fires times; max_fires is a positive int.",
    )

    def __call__(
        self,
        cron_expr: str,
        *,
        timezone_name: str | None = None,
        max_fires: int,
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
    "FileWatchSourceTool",
    "ListSubscriptionsTool",
    "ListWebhookEndpointsTool",
    "MsgActionBuilderTool",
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
]
